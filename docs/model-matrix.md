# Model matrix

Which model fills which role when the factory builds this repository. It is policy, so it
lives in config (`examples/factory.toml`), not code. Re-evaluate it when the provider model
lists change.

Rules that drive the choices:

1. **The reviewer is never the implementer's model family.** Cross-model review finds
   different bugs. On PR #11, Codex, a Claude reviewer and CodeRabbit each found distinct real defects.
2. **Planning and plan review use different families too.**
3. Spend the strongest model on planning and review, where one mistake is expensive. Use the
   fast coding model for the implementation loop. Use cheap models for high-volume triage.

| Role | Profile | Model | Why |
| --- | --- | --- | --- |
| Planner / spec writer | `claude-opus` | `claude-opus-5-5` | Decomposition and trade-offs from a loosely specified issue |
| Plan reviewer | `codex-astra` | `gpt-6.2-astra` | Codex's most capable model; independent of the planner's family |
| Implementer, repair | `codex-sol` | `gpt-6.2-sol` | Codex's fast go-to coding model for edit/test loops |
| Hard-task implementer | `codex-astra` | `gpt-6.2-astra` | Escalation when `sol` exhausts its repair budget |
| Diff reviewer | `claude-opus` | `claude-opus-5-5` | Different family from the implementer |
| Hunter (Autofix) | `claude-sonnet` | `claude-sonnet-5-5` | Broad read-only scanning at moderate cost |
| Verifier (Autofix) | `codex-sol` | `gpt-6.2-sol` | Reproduces a finding independently of the hunter's family |
| Triage, dedupe | `claude-haiku` | `claude-haiku-5-5` | Cheap and fast; low stakes |

Sources: Codex IDs and descriptions come from the host's Codex model list
(`~/.codex/models_cache.json`; `gpt-6.2-astra` "most capable for complex coding",
`gpt-6.2-sol` "fast, go-to model for coding"). Claude IDs are the current Anthropic model ids.
`claude-fable-5-1` is left out by default because it needs separate usage credits; add it as a
profile if you want it for planning.

The effective model is recorded on every stage row (`oh-factory status`). A provider rejects an
unsupported override, which blocks that stage with the provider's error.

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
