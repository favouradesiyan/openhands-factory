# Model matrix

[Documentation index](README.md) · [Configuration](configuration.md) · [Live smoke procedure](smoke-procedure.md)

The canonical supervised delivery template is
[examples/self-development.toml](../examples/self-development.toml): planning and
implementation request **Opus 5.6 (`opus`) → Astra (`gpt-6.3-astra`) → Sol
(`gpt-6.2-sol`)**; reviews request **Sonnet 5.6 (`sonnet`) → Astra → Sol**.
Follow the [self-development guide](self-development.md) to verify your native
client selectors before use. The template is dry-run by default and uses the
SCM Delivery review gates. This is configuration policy, not proof that every
account or installed adapter supports those selectors.

The older manual executor smoke example is [examples/factory.toml](../examples/factory.toml).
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
For isolated discovery on 1.67.0 use API roles with response-backed proof.
An ACP backup alias can resolve to the hunter's model even when a completed
conversation reports the alias. The factory rejects legacy `acp-live` proofs
and blocks approval without adapter evidence tied to that completed turn.

For local execution the ACP server's `session/set_config_option` response must report a model matching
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
SDK integration, retry ownership, recorded live evidence and remaining runtime gates.

## Current operator policy (22 December 2026)

The active self-development installation requests **Opus 5.6 (`opus`) → Astra
(`gpt-6.3-astra`) → Sol (`gpt-6.2-sol`)** for planning, implementation and repairs;
reviews request **Sonnet 5.6 (`sonnet`) → Astra → Sol**. The dashboard displays
the protocol selectors and ordered chains. Review selection still skips
models that contributed retained work; a healthy primary is not necessarily an
eligible independent reviewer.

Astra 6.3 passed an isolated native ACP inference check with its exact selected
model reported by the server. This is evidence for the operator's installed
client and account. The older manual smoke example above retains its client-compatible
selectors; adopting the new IDs requires a compatible native client, configured
through trusted command argv, and the same protocol-level identity check.

## Native Claude 5.6 setup

The operator verified native Claude Code **2.1.354**, released Claude ACP adapter
**0.116.0**, and factory SDK **1.67.0** with isolated, no-tool inference on
22 December 2026. Both factory calls returned `READY`. The adapter reported
`opus` and `sonnet` through its selected-model response; the corresponding native
assistant records reported `claude-opus-5-6` and `claude-sonnet-5-6`. The Sonnet
probe also excluded `opus` as an author identity. These are local installation
observations, not remote-server or unattended delivery acceptance.

Use the explicit launcher in the self-development template with your absolute
native Claude and `npx` paths. It pins `@agentclientprotocol/claude-agent-acp@0.116.0`,
sets `CLAUDE_CODE_EXECUTABLE`, and pins the aliases using
`ANTHROPIC_DEFAULT_OPUS_MODEL=claude-opus-5-6` and
`ANTHROPIC_DEFAULT_SONNET_MODEL=claude-sonnet-5-6`. This uses the provider's
[documented alias settings](https://code.claude.com/docs/en/model-config) and the
adapter's [native executable support](https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.116.0/README.md).
No model-equivalence exception is added to the factory.

The SDK's older default adapter **0.99.1** rejected full 5.6 selectors in the
probe. Adapter 0.116.0 accepted them but reported the family aliases, so asking
the factory for a full version ID correctly produced `ModelMismatch` before
inference. Request the server's `opus`/`sonnet` selectors with explicit version
settings. ACP verifies those family selectors; it does not prove a version from
a menu label or an SDK-echoed request. Repeat the local acceptance check after
client/adapter changes. The newer adapter also emits `auth/status_update`
notifications unsupported by SDK 1.67.0; both probes completed despite those
logged warnings. No SDK upgrade or remote contract acceptance is implied.

## Native Codex client versions

On 22 December 2026, the operator verified both `gpt-6.3-astra` and `gpt-6.2-sol`
with native CLI **0.179.0** and ACP **2.16.2**, built unmodified from release commit
[`d2dce1d8d893bb89d0a12002a5958f0ad75eadc5`](https://github.com/agentclientprotocol/codex-acp/tree/d2dce1d8d893bb89d0a12002a5958f0ad75eadc5).
Both factory probes returned `READY` with exact protocol-selected model IDs.
The operator's eight role configurations use this verified launcher. These are
local dispatch checks, not remote identity, induced-outage or unattended delivery acceptance.

The exact 2.16.2 release was not yet published on npm at verification time.
The self-development template therefore requires a separately installed adapter
path rather than silently selecting the SDK default. To reproduce the verified
source build, choose a new operator-owned directory outside agent workspaces:

```sh
(
set -eu
: "${ADAPTER_DIR:?Set ADAPTER_DIR to a new absolute operator-owned directory}"
case "$ADAPTER_DIR" in /*) ;; *) exit 1 ;; esac
git clone --branch v2.16.2 --depth 1 https://github.com/agentclientprotocol/codex-acp.git "$ADAPTER_DIR"
cd "$ADAPTER_DIR"
test "$(git rev-parse HEAD)" = d2dce1d8d893bb89d0a12002a5958f0ad75eadc5
npm ci --ignore-scripts
npm run build
)
```

Stop if the commit check or any build step fails. Replace the template's adapter
path with `$ADAPTER_DIR/dist/index.js`, its Node path with `command -v node`, and
`CODEX_PATH` with the verified native CLI executable. The directory must be
absolute and must not be writable by role agents. Repeat factory identity and
inference checks after native-client or adapter updates. Removing these commands
reverts to the older SDK defaults; it does not establish backup model support.

The earlier operator installation used ACP adapter 2.2.2, which bundles Codex CLI 0.160.1,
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

## Choose models for a new project

1. Choose providers allowed to receive that repository's data. Use separate work
   and personal credentials/configuration, even when the visible model name matches.
2. Give planning and difficult review a model capable of the task; use an efficient
   implementation model where it passes the project's checks. There is no universal
   capability guarantee encoded in profile names such as `sol` or `astra`.
3. Configure at least two distinct verified identities and enough spare capacity
   for independent review after fallback. A third identity may be necessary when
   two models contributed retained work to one implementation.
4. Use exact server selectors and verify the installed adapter/client. This host's
   raw-protocol native inference checks passed `opus`, `gpt-6.2-sol` and
   `gpt-6.2-astra`; that is evidence for that installation, not account-wide access
   on every machine. The manual smoke example retains the older client-compatible IDs; replace
   them only after validating your chosen client. A custom launcher belongs in the
   trusted `command` argv, outside agent-controlled workspaces.
5. Run a disposable live smoke, record requested/server/persisted identity, then
   exercise fallback and cooldown recovery. Keep fixture-injected failures labelled
   separately from an observed real provider limit.

A real Claude usage-limit response on the operator host caused automatic fallback
to Sol with a persisted cooldown and retained contributor history. A separate
controlled smoke covered cooldown reuse, independent Astra review and return to
Claude after expiry. These checks demonstrate provider fallback; they do not prove
safe takeover from every interrupted writer. Newly enrolled deliveries stop at
`WorkspaceDrainRequired` when an attempt may still contribute, even if a backup
model is healthy. Unattended handoff remains gated by #26 and the deployment pilot.
