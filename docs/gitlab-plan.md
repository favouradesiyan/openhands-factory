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

## Issue #27 interim identity repair

The pinned transport above already supplies project encoding, pagination and token
isolation. The shared Delivery record and Feature membership already persist
repository/source identity. This repair reuses them: the only new coordination
state is the delivery's canonical `destination` (normalized API root plus numeric
project ID). All project REST endpoints use that ID after one validated lookup;
issue and MR responses must confirm ownership. Project redirects are rejected
before credentials or bodies can be resent. Legacy deliveries with no trusted
binding require explicit reconciliation rather than adoption of today's path owner.

Numeric REST identity does not make a mutable Git HTTPS path immutable. A path can
be reassigned immediately after a preflight, even if both projects have the same
branch SHA. The shared GitLab push adapter therefore refuses every push before
bundle creation or Git execution. New enabled deliveries fail admission before
checkout/agent work; dry-runs remain available. Previously pushed delivery records
lack a trusted destination binding and cannot resume CI or feedback polling.
Polling skips them without changing their saved `published` status; explicit
submission reports `SourceMismatch`. Their local artifacts remain intact, and
existing MRs can be inspected directly on GitLab or through adapter read methods.
There is no supported legacy-binding reconciliation procedure yet; that remains
part of #27. Numeric REST reconciliation requires both a trusted saved binding
and an already pushed reviewed SHA, which this change does not establish for
legacy deliveries. GitHub behavior is unchanged. These guards
are the minimum custom behavior missing from the upstream transport, not a second
publisher or scheduler.

This does **not** complete #27's normal-publication acceptance or unlock Jira's
GitLab destinations. A later change needs authoritative proof that the presented
credential can write only the bound project, with an actual receive-pack
reassignment test on supported GitLab versions. A project-token label or a repeated
REST preflight is insufficient. No numeric Git clone URL is assumed, no token is
provisioned automatically, and no live GitLab rename/push test was performed here.
