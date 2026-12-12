# Astra 6.3 repository review — 12 December 2026

[Documentation index](../README.md) · [Research and operating roadmap](../factory-improvement.md)

Reviewed main `a39a8f4dceb356c3c9b076caec8fd9cafa359ca1` in an isolated,
unchanged checkout. The factory completed job `repo-review-20261212`, recording
`gpt-6.3-astra` with identity source `acp_config_option_response`. This is
coordinator evidence, not a model's claim about itself.

**Verdict:** the repo can support supervised self-development through its gated
issue-delivery path. It is not ready for unattended publication or a simple managed
plugin installation. Its strongest parts are persisted evidence, independent
model selection, exact-commit checks and trusted draft publication. The main
weaknesses are incomplete handoff guarantees, inconsistent integration paths and
insufficient acceptance evidence under the shipped defaults.

## Findings and disposition

This is a maintainer synthesis of the independent report. Source locations refer
to the reviewed revision. Reported reproductions used credential-free probes;
source-inspection findings still need a failing regression before implementation.

| Finding | Evidence | Disposition |
| --- | --- | --- |
| An unchanged rejected plan can later receive approval | `state.py:694–741`, `delivery.py:868–875`; reviewer reproduced identical digest accepted after rejection | #47: track unresolved findings and progress. Do not treat a digest change alone as correctness or forbid evidence-backed reversal of an erroneous review. |
| Writer protection varies by delivery phase and repair configuration | `delivery.py:630–647,827–859,909–941`, `coordinator.py:255–259,395–405` | #26: cover initial work, published repairs, manual/legacy paths and checks consistently. |
| Pinned 1.67 runtime release cannot prove an exact activation stopped after registry loss | Upstream runtime registry and release source; existing remote tests | #46 now tests the newly released 1.69 public archive API. The audit's 1.67 conclusion is not a review of 1.69. |
| GitHub JSON/resource validation is inconsistent | `scm.py:161–210,228–258`; malformed responses and wrong issue number reproduced | #43 recovery is active. Preserve its explicit upstream-helper reuse scope. |
| Some state writes omit transactional lease ownership | `state.py:366–379,535–545,592–626`; stale unguarded save reproduced | #49: use existing ownership checks inside the write transaction. |
| Check environment and outbound evidence can expose credentials | `coordinator.py:50–78`, `delivery.py:919–944,993–1019,1127–1136`; fencing does not redact | #48: minimal check environment and bounded redaction before external disclosure. No real leak was observed. |
| GitHub lacks some inherited Git isolation already applied to GitLab | `scm.py:108–159`, `gitlab.py:167–176` | #15: reuse the existing sanitizer with GitHub boundary tests. |
| Remote ACP discovery uses weaker selected-model evidence than delivery | `discovery.py:226–235,318–351`, `executors.py:182–220` | #7: require equivalent server evidence or restrict verified discovery to response-backed API profiles. No live substitution was observed. |
| Manual self-build smoke does not enforce delivery review verdicts | `examples/factory.toml`, `coordinator.py:113–198` | #8: canonical self-development must use existing SCM Delivery gates; label manual smoke accordingly. |
| Some provider failures lose cooldown/classification before fallback | `coordinator.py:372–422`, `discovery.py:357–358,423–430` | #16 reopened: retain availability evidence without bypassing the writer-drain block. |
| Autofix does not require the saved reproducer to pass on the repaired commit | `autofix.py:947–984,1049–1059`, `delivery.py:1221–1238` | #7: replay against the repaired exact commit before publication. |
| An uncertain issue-create recovery can retry after a temporarily empty search | `autofix.py:352–378,884–918`; compare `feature.py:278–317` | #7: test delayed visibility and reuse conservative pending-create reconciliation. |
| Public model example differs from active operator policy | `examples/factory.toml:5–31`, `docs/model-matrix.md` | Operator policy is already Claude → Astra 6.3 → Sol 6.2. This change documents that distinction; #8 owns a validated portable delivery template. |
| Intake failures can appear as a successful idle poll | `delivery.py:191–256`; denied read with no persisted run reproduced | #15: distinguish idle/busy/dependency waiting from infrastructure failure while continuing other eligible work. |
| Tests and installation examples do not consistently exercise product defaults | Shared delivery fixture sets zero repairs; some recovery tests differ from operator docs | #8/#14: small default-policy acceptance matrix, clean installed package and corrected recovery guidance. |

## What changes next

1. Complete the isolated #43 recovery, preserving its previous feedback and history.
2. Fix outbound credential boundaries (#48), transactional state ownership (#49)
   and failure classification/cooldowns (#16). These are concrete correctness work.
3. Make repairs demonstrate progress (#47). Target completion within three repairs;
   retain two buffer rounds, existing evidence and the five-round cap. Count
   provider retries separately. Exhaustion must trigger diagnosis, not unlimited
   automatic fresh-job substitution.
4. Use #46's executable evidence to choose the supported #26 lifecycle integration.
   Keep unattended publication disabled until the actual late-writer pilot passes.
5. Complete Autofix's repaired-commit proof and the canonical installed self-build
   template, then run disposable Jira/GitLab and clean-install acceptance.
6. Replay a small fixed-commit task set to compare reliability, cost where known,
   and repair convergence before adopting further model or harness changes.

The independent report suggested deleting unused vendored GitHub transport.
That advice conflicts with #43's current task to integrate those helpers, so it
is deferred until that task lands and actual unused code can be measured. It
also suggested broader refactors; those are lower priority than the concrete
correctness and acceptance gaps above. No second scheduler or runtime registry is
justified. Release Please setup remains #21; creating release 0.0.1 remains deferred
until the agreed backlog is complete.

## Verification limits

Astra mapped the repo, inspected high-risk paths and relevant tests, parsed 78
Python files, and reported targeted in-memory probes for JSON decoding, issue
identity, repeated plans, stale state writes and idle polling. It did not run the
complete pytest suite, live provider exhaustion, Docker, tracker acceptance,
Agent Canvas installation or a clean-machine walkthrough. Its checkout remained
clean. These limits prevent this report from being treated as a deployment approval.

The full report and coordinator receipt are retained in the operator runtime's
`reports/astra-6.3-audit-20261212.md`, with the completed job visible in the dashboard.
