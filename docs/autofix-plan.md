# Autofix implementation and reuse

Reviewed plan: APPROVE. Surveyed extensions at
`c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8` and SDK/tools/workspace 1.67.0.

- Reuse `github-issue-triage` readiness labels through Delivery.tick/submit.
- Reuse `github-repo-monitor` and OpenHands Automations for external scheduling;
  add only a bounded one-shot command, no daemon or automation installer.
- Apply `qa-changes` functional reproduction methodology: actually execute the
  behavior, retain command, source/input hashes, exit status and bounded output.
- Apply `cve-remediation-factory` separation of discovery and remediation,
  durable finding identity, existing-work reconciliation and outstanding caps.
- Reuse SDK Agent/ACPAgent/Conversation and DockerWorkspace/Agent Server for
  enforced read-only source mounts and separate scratch, not a new sandbox.
- Reuse StateStore jobs/evidence, Lease/shared capacity, SCM issue helpers,
  feature/dependency admission, and Delivery's exact-head checks, reviews and
  trusted draft publisher. Never merge.

New code is limited to role coordination: opt-in hunter/verifier policy;
immutable source/evidence binding; independent effective models; a durable scan,
findings and issue association ledger; caps and deadlines; trusted explicit
promotion; and allowed-path gates on delivery and feedback repairs. Upstream
skills/SDK do not provide that cross-model, cross-source admission ledger.

Isolation is mandatory: no local unrestricted fallback. A fresh SDK Docker
workspace mounts only a credential-free source export read-only; no host home,
sockets or writable host mounts. Native ACP credentials are not mounted. A
separate wall-clock deadline bounds SDK startup, conversations and reproduction;
ACP prompt_timeout alone is only an inactivity limit.

Acceptance: real seeded reproduction and corrected negative control; durable
replays, model conflicts, no-evidence rejection, caps/restarts/capacity/deadline,
marker reconciliation, allowed paths/renames/symlinks, existing admission gates,
and one exact-SHA reviewed draft with fake SCM. Real Docker boundary coverage
runs without credentials when the local Agent Server image and daemon exist.

## Review repairs

- Resolve re-exports in the existing isolated probe and compare callable identity
  and bound arguments before creating another finding.
- Keep the promotion scope in the finding ledger across refreshes. Delivery's
  existing diff gates enforce that scope alongside current policy.
- Reuse the scan budget for credential failures and corrected paths on unapproved
  candidates. Unpublished jobs blocked by credentials can refresh stale evidence
  and use the existing delivery restart to run checks and review again.

## Fallback integration

A restart on a fresh checkout discards the previous checkout's reset baselines,
but retains attempt counters, history and contributor identities. Unknown
contributors are not cleared to obtain review approval.

Legacy published drafts without sufficient effective-model provenance fail closed
with `ModelIdentityMissing` or `ModelConflict` under the fallback identity policy.
They do not proceed to read-only feedback polling; retaining a draft URL alone is
not evidence that polling or repair can resume. Recovering these records requires
trusted provenance reconciliation, not guessed model identities or a retry reset.

## Uncertain promotion recovery

Reuse survey: the installed `cve-remediation-factory` skill supplies the separation
of findings and remediation, and `github` supplies provider operations. The SDK
owns conversation/workspace persistence; it does not supply an Autofix tracker
create receipt. Reuse Feature mirror reconciliation semantics, existing SCM
helpers, canonical issue identity, the Autofix scan lease and owned `save_finding`.
The finding stores its pending token/request and settled receipts directly; there
is no second scheduler or generic ledger. Missing search results retain uncertain
writes and capacity. Explicit never-sent reconciliation does not create an issue.
Credential-free fake-SCM tests cover lost responses, delayed visibility, restart,
stale evidence, token replay and destination/lease changes. Live tracker acceptance
is separate and is not claimed by these tests.

## Repaired-commit acceptance

Reuse the existing tracked-source export, `DiscoverySandbox.reproduce`, SDK
DockerWorkspace, delivery checks receipts and repair accounting. The only new
coordination is an exact-commit receipt for the saved discovery harnesses and a
publication gate requiring their expected result. It introduces no scheduler,
model call, database schema or sandbox implementation. Replay interruptions are
recorded separately from host check execution so read-only retries do not imply
an abandoned host writer. Existing writer-drain requirements remain unchanged.

Credential-free regression coverage includes unfixed/fixed implementations,
distinct harnesses, receipt binding, restart/backfill, feedback regression,
infrastructure interruptions, lease loss and tracked export boundaries. Real
Docker/provider acceptance remains a separate requirement.
