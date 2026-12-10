# Model matrix

The standing configuration is [examples/factory.toml](../examples/factory.toml).
It requests Claude primaries and ordered, all-Codex fallback chains. Role selection
skips any reviewer candidate used by its author, including contributors whose
partial work was retained. This often selects a Codex reviewer even when Claude
is healthy. Independence requires different **verified effective model IDs**;
using different families remains the preferred policy when capacity permits.

| Role | Requested primary | Ordered fallback profiles |
| --- | --- | --- |
| Planner | `claude-opus` / `claude-opus-5-5` | `codex-sol`, `codex-astra` |
| Plan reviewer | `claude-opus` / `claude-opus-5-5` | `codex-astra`, `codex-sol` |
| Implementer, repair | `claude-opus` / `claude-opus-5-5` | `codex-sol`, `codex-astra` |
| Diff reviewer | `claude-opus` / `claude-opus-5-5` | `codex-sol`, `codex-astra` |

The Codex profiles request `gpt-6.1-sol` and `gpt-6-astra`, as reported in the
operator's local model cache on 2026-12-10. The previously requested `gpt-6.2-*`
IDs were rejected by ACP and silently replaced by the server default. Cache
membership is not evidence that a session honored its model selection.
`ACPAgent.current_model_id` must match the requested ID before the first prompt;
a missing or substituted ID blocks with `ModelMismatch`.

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
