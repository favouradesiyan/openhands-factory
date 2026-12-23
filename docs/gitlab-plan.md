# GitLab adapter plan and upstream reuse survey

Implementation follows the reviewed transport/adapter plan, with all three
REQUEST_CHANGES corrections applied. Survey source: a local checkout of
[OpenHands extensions](https://github.com/OpenHands/extensions/tree/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills)
at `c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8`, installed SDK 1.67,
and the locally saved issue #1 specification. Implementation never queries live
provider or repository APIs.

| Existing behavior surveyed | Reused behavior / reason for adapter glue |
| --- | --- |
| `gitlab-issue-to-mr` | Already provides label intake, scheduled/signed event discovery, GitLab project encoding, REST pagination, draft titles, MR creation, credential handling and one-conversation delivery. Keep its API conventions and `Draft: ` creation convention. Do not install another poller, webhook handler or station state machine. |
| `gitlab-mr-reviewer/scripts/common.py` (also shared by `gitlab-prd-refiner`) | Vendor only `_request` and the client's request, pages and path methods, with MIT license and pinned provenance. These are independently reusable without importing automation settings or making credential-discovery requests. Local changes isolate the publisher token and secure redirects. |
| `gitlab-mr-reviewer` | Exact-head review and SHA-deduplicated notes already exist upstream. Use it as an optional subsequent station; retain this repository's cross-model review gate. No automatic feedback/repair loop here. |
| `gitlab-prd-refiner` | Already reads issue descriptions/discussions and publishes refinement notes. Use upstream for requirements refinement. It does not enumerate Epic hierarchy or supply the durable cross-model role pipeline. |
| `gitlab` | Existing direct API/MCP instructions cover interactive GitLab access. Do not forward its publisher credentials or credential-bearing remote instructions to implementation roles; this task explicitly requires publisher isolation and credential-free remotes. |
| SDK `Agent`, `ACPAgent`, `Conversation`, ACP presets and workspace support | Continue using the existing executors unchanged for internal API roles and ACP roles. No new model client, agent runtime, Agent Server, Canvas or automation layer. |
| Existing SCM/delivery/state/lease/environment code | Reuse intake admission, role assignment, exact-SHA checks/review, immutable issue snapshot, SQLite leases, restart reconciliation and publication gate. Extract the existing checkout/trusted bundle push into one base shared by both providers. |

The new code is the boundary between the pinned upstream API helpers and this
repository's coordination contracts: project/issue/MR mapping, capability-aware
Work Item hierarchy reads, CI/discussion access, configured provider selection,
and extending existing publisher environment scrubbing. Upstream stations cannot
be invoked as whole workflows without bypassing the durable independent role
reviews and trusted publisher boundary. Work Item children carry their own
namespace and project because IIDs collide across projects; graph scheduling and
tracker writes remain outside this issue.

Corrections required by review:

1. Use a per-request urllib opener that rejects a redirect to a different origin,
   including HTTPS-to-HTTP, before forwarding `PRIVATE-TOKEN`. Do not change
   global urllib state. Test the real redirect handler with in-memory responses.
2. Require the API's clone URL to be credential-free HTTPS on the configured API
   instance origin. Reject it before any Git invocation for checkout or push.
   Scope transient Git auth to that origin and disable Git redirects. Different
   clone hosts are unsupported, including private hosts requiring another token.
3. Read capabilities from GraphQL schema/widget responses rather than inferring
   them from Work Item type. A supported Task or Epic with no children returns
   `[]`. Missing widget and missing schema are explicit offline fixtures, never
   assumptions about a live Task.

Verification: credential-free tests cover configured roots/subgroups/numeric IDs,
transport pagination, redirect/clone boundaries, publication mismatches,
post-creation crash reconciliation through the real adapter, internal role
selection, hierarchy pagination/empty results/capability errors, pipeline and
discussion wire formats, and publisher isolation. Run `./.venv/bin/python -m
pytest`; live acceptance is an operator procedure in `smoke-procedure.md`.

## Follow-up after the scheduler merge and Codex review

Reuse the shared coordinator SCM cache introduced by #5, selecting the GitLab
adapter there so ordinary delivery and dependency checks use the same instance.
Keep both providers’ packaged upstream provenance files. Map GitLab’s merged
state into the shared Draft contract for existing dependency gates.

The pinned transport exposes HTTP requests, not MR preparation. Add only a
bounded adapter read (three retries, 0.5 seconds apart) when GitLab has not
populated a returned MR SHA. Use it for publication and restart reconciliation;
keep exact-SHA and draft ownership validation after the read. Cover eventual
readiness, exhaustion, an actual changed SHA, and ownership changes with fixtures.

The integration review reproduced a feature-admission bypass through numeric/path
aliases. Reuse the existing cached project metadata to identify GitLab issues by
normalized instance API root and project ID. Resolve canonical graph references
through the coordinator, and reject duplicate resolved mappings before delivery.
Tests cover both aliases, membership after a restart/configured-alias change, and
distinct instances with the same project ID. No new API client or tracker is added.

Follow-up validation also covers legacy raw GitLab membership and alias-qualified
manifest edges. Legacy membership lacks an instance identity and is not safe to
migrate automatically, so GitLab identity resolution blocks until an operator
reconciles it. Normalize dependency references before local-task rewriting, graph
cycle checks and merge evidence lookups, preserving prerequisite snapshots.

## Issue #27 identity and publication repair

The pinned transport above already supplies project encoding, pagination and token
isolation. The shared Delivery record and Feature membership already persist
repository/source identity. This repair reuses them: the only new coordination
state is the delivery's canonical `destination` (normalized API root plus numeric
project ID). All project REST endpoints use that ID after one validated lookup;
issue and MR responses must confirm ownership. Project redirects are rejected
before credentials or bodies can be resent. Legacy deliveries with no trusted
binding require explicit reconciliation rather than adoption of today's path owner.

Numeric REST identity does not make a mutable Git HTTPS path immutable. The
supported branch-publishing path now proves the actual secret is a project access
token for the bound numeric project: read token self-information, then look up that
exact token ID among that project's resource bots. Match its user ID and require
active, unrevoked, unexpired metadata, `api` and `write_repository` scopes, and
Maintainer or Owner access. This check runs at enabled delivery admission and
again before push; it is not a cached authorization flag. The process uses the same
captured secret for REST and Git. The existing trusted bare-repository push still
uses the reviewed SHA, expected remote SHA and disabled redirects. A numeric
project refresh supplies the current same-origin clone URL. If that URL is reused
between refresh and receive-pack, GitLab must deny this project's token permission
to write the replacement project. No broad credential fallback is permitted.

Checkout separately captures the base branch SHA through numeric REST and rejects
a different fetched HEAD before returning to delivery. A persisted `checkout_source`
receipt binds that SHA to the numeric destination and base branch. Every resume
requires this receipt to match the saved checkout; it does not require the historical
base to equal today's moving branch. Already-bound records missing this receipt
fail closed with `CheckoutSourceUnverified` without restarting or erasing evidence.
Autofix replacement stores that receipt in its prepared checkout record before
renaming directories and validates it again on resume before installing the base.
The restart transaction also retains the original receipt so interruption before
staging completes can resume safely. Publication admission runs before installing
either a new or recovered checkout; saved-base verification requires the receipt too.
Enabled delivery checks token admission before each pending role, including feedback
verification; completed roles and numeric REST-only polling do not need a new agent.
Discovery pins numeric repository and base when the scan is created, before scheduling
refreshes, and checks that binding throughout resumed work.
GitLab Git operations strip inherited Git overrides and askpass commands, ignore
global/system configuration, and allow only HTTPS for authenticated fetch/push.
The bundle import remains a credential-free local operation in trusted staging.

This reuses the existing transport and Git publisher; no token provisioning, custom
Git proxy or new publisher is introduced. The extra token checks supply the missing
server-enforced destination capability. Broad PAT/group tokens remain usable for
permitted numeric REST reads (MR metadata writes now require the same proof), but do not
pass the branch-publication gate. Project tokens can read other Internal projects
in some configurations; this is a repository-write boundary, not a universal read
restriction. Stock Developer tokens cannot introspect project tokens, so the
self-verifying path requires Maintainer access. The live instance must support both
introspection endpoints and enforce the documented project-bot membership boundary.

Primary evidence: [project token guarantees and membership](https://docs.gitlab.com/user/project/settings/project_access_tokens/),
[token metadata API](https://docs.gitlab.com/api/project_access_tokens/),
[self-information API](https://docs.gitlab.com/api/personal_access_tokens/#get-details-on-a-personal-access-token),
[resource-scoped token lookup](https://gitlab.com/gitlab-org/gitlab/-/raw/master/lib/api/helpers/resource_access_tokens_helpers.rb),
[Maintainer permissions](https://gitlab.com/gitlab-org/gitlab/-/raw/master/config/authz/roles/maintainer.yml),
and [token scopes](https://docs.gitlab.com/security/tokens/access_token_scopes/).
The scope documentation distinguishes `api` from `write_repository` for project
access tokens; do not assume a personal token's Git permission implications apply.

Credential-free tests cover the positive trusted push, rejection before Git,
revocation after admission, source-secret replacement, numeric refresh, same-origin
self-information redirects and denial without credential fallback. They do not
prove live receive-pack enforcement. Run the path-reassignment acceptance in
`smoke-procedure.md` on the supported instance/version before deploying this path.
No live GitLab writes or credential provisioning were performed for this change.

## Explicit legacy delivery reconciliation

An old `published` status is not proof of a trusted destination. Legacy records
without `destination` are skipped by polling; explicit submission returns
`SourceMismatch`. Their work, attempts and review evidence stay intact.

A maintainer can reconcile one record only after all of the following checks:

1. Stop every worker using that state database and back up the database and saved
   checkout. Export the exact delivery JSON and its job/stage records for comparison.
2. Establish the original normalized instance and numeric project ID from trusted
   historical evidence: an original numeric feature binding tied to this delivery,
   an independently retained project record, or an authoritative GitLab audit trail.
   Today's resolution of the old namespace, a familiar branch, or a matching IID
   is insufficient. Also establish that the recorded `base_sha` came from the
   bound project's named base branch, using a trusted historical checkout/branch
   record or independently verified GitLab evidence. A commit merely existing in
   the project is not proof it was that branch's base. If either the historical
   destination or checkout source cannot be established, leave the
   record blocked and create a separately approved delivery instead.
3. Using numeric project routes, verify the issue IID and `project_id`; for an
   existing draft verify its MR IID, both source/target project IDs, source/base
   branches, issue marker and exact remote head. Match the head to the saved
   publication intent/reviewed SHA and the passed checks and independent review
   evidence. Stop on ambiguous ownership, changed requirements or missing evidence.
4. Record the approving maintainer, time, canonical destination, issue/MR IDs and
   evidence references outside the agent workspace. With workers still stopped,
   update only that delivery's proven `destination` and, where missing, its
   `checkout_source` object (`destination`, original `base`, original `base_sha`
   under the `sha` key) in a single SQLite transaction,
   conditional on the complete saved JSON still matching the exported record.
   Require exactly one updated row; otherwise roll back and inspect the change.
   Do not reset status, counters, contributor identities, receipts or review results.
   This is an explicit reviewed state repair, not an automatic migration command.
5. Reopen through the normal coordinator. It must match the saved destination before
   project reads, then pass the existing issue, SHA, review and publication gates.
   Reconciliation does not grant approval or guarantee resumption: other missing
   provenance may still block. A new Git push also requires the verified project
   token above. Rotating credentials does not establish historical ownership.

This procedure introduces no broad database backfill or old-path adoption rule.
No live legacy records were changed as part of the implementation.

## Complete Feature bindings before mirror creation

The remaining #27 gap was a Feature imported before its mirrors existed: its
unbound tasks retained a mutable repository path. A restart after reassignment
could create a mirror in the new project. Imports now capture each participating
GitLab project's canonical numeric destination, including the parent even under
approved-spec policy. They capture once and reject a changed result; an existing
import is returned without overwriting receipts. Validation checks all bindings
before mirror/parent content reads, creation, returned-mirror binding and scheduling.
Legacy graphs without these receipts fail closed without resetting work or history.

The existing mirror-attempt ledger now also reserves GitLab creates before POST,
retains uncertain results across interruption, and binds only an exact visible
marker under the current scheduler lease. No new tracker client, retry loop,
schema table or Jira-specific delivery is introduced. The pinned upstream transport
and existing SDK, numeric REST adapter, shared Delivery and trusted publisher remain
in use. The upstream factory skill's Jira station targets GitHub; the subsequent
[#9 Jira adapter](features.md#jira-cloud-intake) reuses these bindings with quoted
mirror text and mandatory parent-label approval. Live site acceptance remains open.

Credential-free regression tests reproduce the original replacement-project write
and verify pre/post-mirror restart, parent-only and child project changes, different
API origins, duplicate aliases, invisible accepted creates, and expired scheduler
ownership. Existing project-token tests cover rejection without broad-credential
fallback. No live provider write, old #9 binding, or running database was changed.

## Explicit legacy Feature reconciliation

This is a reviewed repair of one historical graph, not a migration or a way to
adopt a replacement project. The existing `feature-reconcile-mirror` command only
reconciles a pending create; it cannot establish missing destination identity.

1. Stop and drain every worker using the database, then back up the database and
   checkouts. Export the exact `features.data` JSON for the feature and its related
   membership, mirror-attempt, delivery, job and stage records. Keep those originals
   with the incident record; no worker may resume during the repair.
2. Establish each original GitLab destination, including the parent and every
   unmaterialized child's configured project name, from trusted historical evidence.
   Suitable evidence includes an approved numeric project mapping retained at import
   or an authoritative audit trail. A bound child's identity proves only that child's
   destination, not a separate parent or sibling. Today's path lookup, matching IID,
   branch name or issue text is insufficient. If any required original destination
   cannot be proved, leave the graph blocked.
3. Verify the current configuration resolves to those original destinations. Use
   numeric project routes to check existing issue/mirror ownership and exact saved
   markers; preserve any uncertain create attempt. Restore a changed configuration
   to the proven original project rather than changing a saved receipt to the new
   path owner. Record the maintainer, time, original error and evidence references.
4. Prepare a copy of the exported graph with only the proven missing entries added:
   `destinations[project_name] = "<normalized_api_url>/projects/<numeric_id>"`.
   For example, `destinations["service"] = "https://gitlab.example/api/v4/projects/81"`.
   Do not overwrite an existing binding, immutable spec, task identity, membership,
   mirror attempt, delivery, counter, contributor or review result. If and only if
   the graph's current block is `SourceMismatch` caused solely by these now-proven
   missing bindings, the reviewed repair may also set its current status to
   `pending` and clear its current `error_code`/`error`, retaining the original block
   in the incident export. Other blocks remain unchanged.
5. With workers still drained, use a single SQLite transaction (`BEGIN IMMEDIATE`)
   and a parameterized conditional update:
   `UPDATE features SET data=? WHERE feature_id=? AND data=?`.
   Bind the reviewed replacement JSON, exact feature ID, and complete original JSON
   text respectively. Require exactly one changed row before commit; otherwise
   roll back and investigate. Keep the original and replacement records in the
   incident evidence. Never apply a table-wide backfill or delete a graph to retry.
6. Resume through `feature-tick`. The usual identity, approval, issue, lease, check
   and independent review gates still apply; this repair grants no publication
   approval. If a create remains uncertain, use the existing documented
   `feature-reconcile-mirror` flow only after its destination has been verified.

All #9-related changes in this repair are explanatory cross-references and their
test expectations in this isolated checkout. The Jira-to-GitLab guard remains in
place. Existing #9 working checkouts, live issue bindings, state and history were
not edited.
