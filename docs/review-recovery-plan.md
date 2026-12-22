# Retained unusable review recovery (#52)

The released adapter's structured terminal failure contract prevents new false-success
reviews on the verified local path. It cannot repair historical factory evidence. This
change adds a separate, operator-only command for that existing evidence.

## Reuse survey

The OpenHands SDK 1.67 ACP agent still owns prompt execution, retries, tools, conversations
and exception propagation. Its `normalize_acp_error` and `ConversationRunError` boundaries
remain the authority for new typed failures. No error-text classifier or runtime fork is
introduced. Current extensions `github-pr-reviewer` manages exact-head conversations and
SCM review publication; it does not own the factory's SQLite repair ledger or role identities.
The existing [role fallback survey](fallback-sdk-prerequisites.md#reuse-and-scope) covers the
other intake, review and delivery skills. They remain unchanged.

Factory-specific code reuses requirements-retry inspection, owned leases/capacity, checkout
locks, source/configuration checks, immutable review inputs, fingerprint-bound recovery and
exclusive SQLite transactions. It adds only coordination for retiring one exact unusable
review and preserving its evidence. An independent plan review required deletion of the
discarded review's baseline and verification of settled implementation commit intents;
both use existing initial-repair behavior.

## Scope and verification

CLI, Delivery and StateStore provide plan/apply with explicit drain/no-findings attestations.
Only standalone unpublished v2 initial deliveries qualify. No worker is started by apply.
Original output and identity stay in the receipt/log; author work, progress, checks and repair
reservations are unchanged. Subsequent execution uses the normal coordinator and gates.

Credential-free tests cover captured routing text, exhausted budget, plan and diff recovery,
restart, duplicate/acknowledgement loss, immutable manifests, explicit verdict/progress refusal,
unknown author versus discarded reviewer, baseline retirement, fingerprint restoration,
source association and ownership races, and command routing. Requirements retry is exercised
alongside them because inspection guards are shared. This is not live-provider acceptance,
automatic shutdown proof, or authority to unblock every historical run.
