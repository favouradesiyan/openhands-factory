# Autofix watchdog handoff (#15)

## Reuse survey

The pinned OpenHands/extensions watchdog at
`c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8` consumes the existing two
`software-factory/tests` and `software-factory/review` contexts, verifies CI,
readiness and base currency, and owns merging. It has no Autofix evidence
producer. The SDK runs conversations; the factory owns persisted reproduction,
role independence and exact-commit evidence. Reuse both unchanged.

Reuse Delivery's existing opt-in status transport, durable receipts, publication
guard, remote ownership and lease checks; Autofix's admission, saved-base proof
and repaired-commit replay validation; existing submit/tick recovery. No new
scheduler, status context, public option or merge engine.

## Proposed scope

Enable the existing handoff for fully verified Autofix deliveries. Every success
write must pass the same publication guard as the draft write, including saved-base
discovery admission, allowed paths, independent discovery evidence, independent
implementation review and the original reproducer passing on the exact commit.
The existing evidence digest already includes the repaired replay receipt.

Interrupted handoffs reuse the stored draft and proof. No new role calls, repair
charges, PR creation or replay if the receipt remains valid. Feedback withdraws
review approval before verification and repaired commits get their own statuses.
Changed evidence must validate/replay through the existing lifecycle before any
success status can be written. Existing dry-run and disabled behavior remains.

Published Autofix statuses attest the saved base and exact repaired commit,
matching existing draft feedback/repair semantics. Normal initial publication
still requires current-base discovery. The external watchdog checks base currency;
advancing main must not block feedback withdrawal or same-branch repair.

Legacy/incomplete discovery evidence never produces success. The observation-only
path withdraws review to pending if an existing handoff receipt belongs to the
owned remote SHA, including an unacknowledged success intent. Persist that intent
before POST with the existing receipt helper, rechecking lease and remote ownership.
This pending-only path does not bypass admission for a success, run an agent or
consume a repair. It also precedes refresh of an invalid/missing repaired replay
receipt, including when discovery reacquires complete evidence between delivery polls. Legacy records without handoff receipts make no status writes.

Statuses remain historical exact-commit attestations. This does not authorize
live watchdog activation, automatic draft readiness, upstream base updates or
revision ownership changes. Those remain separately tracked.

## Validation

Real Git/SQLite with fake agents/SCM: success and restart deduplication; lost status
reply then submit/tick retry without repeating roles/replay or publication;
failed original-defect replay; source movement and evidence changes before and
between writes; incomplete legacy evidence; feedback pending and repaired SHA;
lease and owned remote changes; dry-run and opt-out. Run connected Autofix,
watchdog, Delivery and docs suites. Independent plan and final review before PR.
