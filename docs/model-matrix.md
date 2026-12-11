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

The example Codex profiles request `gpt-6.1-sol` and `gpt-6-astra`, which were
verified with the earlier native client. The newer `gpt-6.2-*` IDs require the
updated native client described below. Cache membership is not evidence that
a session honored its model selection.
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

## Native Codex client versions

In the operator installation, ACP adapter 2.2.2 bundles Codex CLI 0.160.1,
whose registry omits the 6.2 IDs. The trusted native launcher sets `CODEX_PATH`
in its command argv to the installed CLI 0.175.0. The operator verified ACP model
selection for `gpt-6.2-sol` and `gpt-6.2-astra` with exact effective IDs and
zero inference prompts. Subsequent explicit native repair and review handoffs
used those 6.2 models for inference with effective-model checks. Earlier native
tests covered `gpt-6.1-sol` and `gpt-6-astra`.

These checks do not establish unattended delivery or automatic fallback acceptance;
the runtime ownership and desktop pilot gates in `docs/automation.md` still apply.
