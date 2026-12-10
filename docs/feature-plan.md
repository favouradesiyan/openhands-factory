# Feature coordination: corrected implementation plan

Surveyed OpenHands/extensions at `c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8`
and installed SDK/tools 1.67.0 before implementation. Issue #1's saved spec was
read from `/tmp/issue1.md`; implementation makes no authenticated tracker calls.

| Existing behavior | Reuse |
| --- | --- |
| `prd` | Human-facing spec writing and acceptance criteria; import its approved output as a normalized JSON task manifest rather than build a second spec author. |
| `github-issue-triage` | Requirements clarification, acceptance criteria, readiness labels; preserve complete child issue bodies. |
| `gitlab-prd-refiner` | External requirements refinement; a future GitLab intake adapter can supply the same normalized graph. |
| `ticket-to-code-change` | External ticket readiness and source mapping workflow; do not create another automation installer. |
| `software-factory` | Existing catalog station setup and host scheduling; feature-tick remains a manually or externally scheduled command. |
| `GitHubRepository.dependencies_complete` | Vendor the unmodified pinned transport module with MIT attribution. Import without construction; inject a recording callback instead of copying its parser or using its closed-issue completion rule. |
| SDK Task/sub-agent definitions and manager | Continue using SDK conversations, tool execution, ACP and role model assignments. SDK task delegation is conversation-scoped; it does not supply a durable SCM merge graph, cross-model delivery approval, or cross-process capacity reservations. |
| Existing Delivery/SCM/Lease | Reuse isolated checkouts, role stages, exact-SHA checks/review, draft publication, provider boundary, lease renewal, credential scrubbing and checkout locks. |

New custom code is restricted to role coordination:

- Persist a normalized immutable feature manifest, repository-qualified membership,
  graph edges and progress in SQLite. Validate missing mappings, duplicate identities,
  unresolved references and cycles before creating tracker objects or dispatching.
- Materialize missing parents/children through the SCM boundary only when target
  projects opt into tracker writes. Reconcile stable markers after interrupted writes.
  Created issues have no ready label; register membership before admission.
- Default approval to the parent's exact maintainer label. Allow explicit project
  policy for an already approved supplied spec. Recheck approval/dependencies in
  Delivery.submit and before publication so ordinary delivery cannot bypass them.
- Resolve bare upstream references in their source repository. Represent cross-repo
  edges with manifest task keys or `provider:owner/repo#N`; reject lossy qualified
  textual references. Never resolve a bare number globally.
- Release dependencies only on an owned delivery PR merged into the configured
  base, matching repo/head repo, branch, source marker and saved reviewed SHA where
  available. Closed issues are insufficient, as are merges into another branch.
- Atomically reserve capacity with the existing owned delivery lease against global,
  actual target-project and owning feature limits. Use spawned processes for independent
  delivery calls: SDK ambient environment mutation is process-wide and the existing
  lock correctly prevents concurrent conversations in one process.

Validation: credential-free fake SCM, local Git, fixture ACP subprocess, restart,
publication revocation, concurrency intervals and shared capacity races. No commits,
pushes, real provider calls or tracker API calls during implementation.

Review corrections: retain all resolvable children under distinct internal keys
when duplicate manifest keys block an import, so the existing membership admission
gate covers every child. Reuse the imported requirements check in the shared merge
predicate before accepting completion or releasing any dependency. Both changes
belong to persistent graph coordination; they add no tracker or execution mechanism.
