# Model matrix

The standing configuration is [examples/factory.toml](../examples/factory.toml).
It requests Claude primaries and ordered, all-Codex fallback chains. Role selection
skips any reviewer candidate used by its author, including contributors whose
partial work was retained. This often selects a Codex reviewer even when Claude
is healthy. Independence requires different **verified effective model IDs**;
using different families remains the preferred policy when capacity permits.

| Role | Requested primary | Ordered fallback profiles |
| --- | --- | --- |
| Planner | `claude-opus` / `opus` | `codex-sol`, `codex-astra` |
| Plan reviewer | `claude-opus` / `opus` | `codex-astra`, `codex-sol` |
| Implementer, repair | `claude-opus` / `opus` | `codex-sol`, `codex-astra` |
| Diff reviewer | `claude-opus` / `opus` | `codex-sol`, `codex-astra` |

The example Codex profiles request `gpt-6.1-sol` and `gpt-6-astra`, which were
verified with the earlier native client. The newer `gpt-6.2-*` IDs require the
updated native client described below. Cache membership is not evidence that
a session honored its model selection.
The ACP server's `session/set_config_option` response must report a model matching
the requested ID before every agent turn. SDK `current_model_id` can echo an accepted
request and is not independent proof. A missing protocol identity blocks with
`ModelIdentityMissing`; a substituted ID blocks with `ModelMismatch`. Model updates
during a turn remain in the contributor ledger and cannot approve a changed or
unknown identity. Legacy model-switch acknowledgements without a reported model
are unsupported for verified factory stages.

For example, if Claude's allowance is exhausted, planning and implementation can
use Sol while their reviewers skip Sol and use Astra. If an implementation
retains partial work from both Sol and Astra, neither can review it: a third
independent model is required. The factory blocks rather than weakening review.

`oh-factory doctor` displays each role's chain and preflight readiness. It does
not spend provider usage or prove model availability/independence. `status`
displays the requested and effective profile/model, fallback reasons, retries,
and active circuit breakers. PR/MR disclosure includes effective models and all
retained contributors. Older stage rows without verified provenance cannot
satisfy independent review.

See [fallback behavior and evidence](fallback-sdk-prerequisites.md) for policy,
SDK integration, retry ownership, and the remaining live-response evidence gap.

## Native Codex client versions

In the operator installation, ACP adapter 2.2.2 bundles Codex CLI 0.160.1,
whose registry omits the 6.2 IDs. The trusted native launcher sets `CODEX_PATH`
in its command argv to the installed CLI. The operator originally verified ACP model
selection for `gpt-6.2-sol` and `gpt-6.2-astra` with exact effective IDs and
zero inference prompts. Subsequent explicit native repair and review handoffs
used those 6.2 models for inference with effective-model checks. Earlier native
tests covered `gpt-6.1-sol` and `gpt-6-astra`.

These checks do not establish unattended delivery or automatic fallback acceptance;
the runtime ownership and desktop pilot gates in `docs/automation.md` still apply.

On 11 December 2026 the host's old hard-coded CLI 0.175.0 path no longer existed.
The prepared runtime uses the stable launcher
`~/.codex/packages/app-server-daemon/current/bin/codex`, then resolving to 0.177.1.
The launcher follows host updates; repeat protocol-level identity checks after an
update. Earlier native checks compared requested, SDK and persisted model IDs;
those checks alone did not inspect the server's raw selected-model response.

On 11 December 2026, isolated native inference checks with raw protocol validation
passed for `opus`, `gpt-6.2-sol`, and `gpt-6.2-astra`. Claude's menu labelled `opus`
as **Opus 5.5**, but the protocol reports the family selector `opus`, not a pinned
version or underlying weights. Requesting `claude-opus-5-5` returned `opus` and was
correctly blocked before inference. Use the exact server selector; menu labels
and SDK-echoed aliases are not independent model identity proof.

When an older run is resumed, owned reconciliation preserves its history and
counters but marks unproven retained authorship unknown. Completed stages with
that uncertainty cannot be reused as approvals. A new verified attempt does not
erase older unknown contributors; only a verified discard/reset can do so.
Proven API-only history is preserved, including when a profile's configuration
has changed since the attempt. No existing database is reconciled merely by
opening it for status.
