# Role fallback and SDK integration (#16)

ACP role fallback is implemented on #6's delivery/feedback state, using #12's
`StageResult.metadata`, `configured_model`, and `StateStore.stage_metadata`
interfaces. This branch does not copy the dashboard. Repair receipts, budgets,
leases, checked/reviewed SHAs and publication gates retain their existing paths.

## Reuse and scope

ACP model proof uses the SDK's existing connection, bounded async executor and
`extract_session_models` contract. SDK 1.67 can report the requested alias after a
successful model-switch acknowledgement, so the factory verifies the raw
`session/set_config_option` response immediately before each prompt instead.
The small compatibility adapter uses ACP's public raw-message observer before
notification validation, so malformed model updates cannot disappear in routing.
Its per-prompt SDK hook checks identity and lease ownership before every internal
retry; the SDK retains normal prompt, retry, tool and notification handling.
Missing compatibility hooks or missing model state fail closed before a prompt.
Legacy model-switch acknowledgements without reported identity are unsupported.
This proves the server's reported selection, not the identity of actual model
weights. In-turn changed/unknown model notifications invalidate the result and
retain their evidence; they cannot undo work already performed. Their evidence is
checkpointed on the coordinator thread when the turn returns or raises, since SDK
notifications arrive on another thread. Abrupt process termination still needs the
separate #26 drain/provenance reconciliation; it is not automatic safe takeover.

The surveyed [OpenHands extensions skills](https://github.com/OpenHands/extensions/tree/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills)
(`github-issue-to-pr`, `github-pr-reviewer`, `gitlab-issue-to-mr`,
`jira-issue-to-pr`, `github-delivery-watchdog`) handle intake, review and delivery
automation. None supplies durable, independence-aware ACP role fallback.
Existing SDK agents, presets, authentication, tools and fresh conversations remain
in use. New coordination code selects roles, records availability/provenance,
and hands retained work to another conversation.

API retries and per-call fallback remain SDK `FallbackStrategy` behavior,
including its budget-exhaustion protection. A small adapter at its public
`try_fallback`/`call_fn` boundary injects runtime credentials into keyless disk
profiles. It also remembers unknown candidate failures: subsequent SDK iterations
make no provider calls, then the adapter propagates the original failure. This
handles SDK 1.67's catch-all candidate loop without touching `_resolved`,
`_profile_store`, session internals, or other SDK private state.
Candidates missing their runtime API key are skipped, with the actionable export
instruction retained in attempt history. If no candidate succeeds, the missing-key
error remains actionable. Completion callbacks identify the selected fallback by
its profile at the public call boundary, scoped to that call, so profiles sharing
a model at different endpoints retain truthful provenance. A later primary call
records the primary again; response model evidence still determines independence.

The initial prerequisite investigation missed two usable public boundaries:
local `ConversationRunError.original_exception` preserves structured ACP error data;
`ACPAgent.step` runs after session initialization and can verify
raw selection responses before sending a provider prompt. The executor extends
that method and the per-attempt `_do_acp_prompt` hook without copying the SDK turn
implementation. The latter is a version-specific compatibility boundary covered
by actual SDK/ACP round-trip tests.

## Isolated discovery on SDK and Agent Server 1.67.0

The stock server accepts `ACPAgent` and rejects the local verified subclass.
A completed conversation's `current_model_id` can echo the requested alias.
Remote quota and overload events also lose typed request data. Only verified
typed originals may trigger provider recovery. Rendered errors, transport
loss and missing adapter identity block automatic recovery or approval.

Credential-free checks cover the creation POST against the stock validator,
the accepted-alias adapter fixture, SDK error rendering and status handling,
and injected typed failures through a spawned worker and pipe. Positive backup
proof uses a controlled executor. [Issue 16 remains open](issue-16-fallback-plan.md)
until a server preserves both turn-bound identity and failure evidence through
the whole path. These checks provide no live provider, SCM or runtime acceptance.
Real reset and Retry-After payloads remain unverified.

## Configuration and behavior

Each profile accepts an ordered `fallback = ["other-profile", ...]`. A project
role can override that list, including `fallback = []` to disable it. Chains
expand depth first, keeping first occurrence order; validation rejects unknown
profiles, self-references, cycles, duplicate entries and mixed ACP/API chains.
Role model overrides apply only to the requested primary.

ACP profiles also accept:

```toml
num_retries = 2
retry_backoff = 1.0
cooldown = 900.0
partial_work = "preserve"
```

Provider usage exhaustion opens a SQLite circuit immediately after the SDK
returns its error. Later roles and restarts skip that profile until the recorded
reset time or cooldown expires. The coordinator records fallback reason and
circuit together before selecting another profile. Transient outages open a
circuit after retry exhaustion. Authentication failures retain the actionable
sign-in message in attempt history; launch failures and timeouts can also select
a fallback. Unknown errors fail closed. Review verdicts, checks, publication
and repair-budget outcomes never trigger provider fallback.

Retry ownership is deliberately explicit with SDK 1.67: connection errors and
JSON-RPC `-32603` prompt failures already receive **three SDK retries**, with
5/15/30 second waits, in the same conversation. The coordinator does not multiply
that budget. `num_retries` and exponential `retry_backoff` apply to transient
errors outside that SDK retry path (for example startup connection loss or a
rate rejection using another RPC code). Its retry observations and scheduled wait
are persisted before waiting. SDK internal retries are not configurable per
profile through a public policy in this release; this remains an upstream gap.
The SDK may retry a usage-limit `-32603` before returning it to the coordinator.

On deliveries, coordinator retry, fallback and reset require proof that the failed attempt
contributed nothing; otherwise the stage waits for an
[operator-attested drain](writer-handoff-plan.md). Manual jobs allow eligible preflight fallback only
before dispatch. SDK-internal retries and per-call fallback stay inside one operation.
After a failed launch or turn, follow [manual recovery](usage.md#recover-a-manual-smoke-job).

A fallback always starts a fresh conversation. By default the working tree is
preserved and the new agent receives a handoff note. Every possibly contributing
model remains excluded from subsequent independent review. Missing evidence,
including an abrupt interruption before identity was checkpointed, fails closed.
Opt-in `partial_work = "reset"` requires a clean Git baseline at stage entry;
on failure/restart it resets tracked changes and removes nonignored untracked
files to that saved stage baseline. It never deletes ignored files or nested Git
repositories. Reset requires a clean tracked baseline without ignored/untracked
residue; if residue survives cleanup, it blocks and retains the contributor ledger.
Reset rejects submodules and checks for directories a baseline file would overwrite
before running Git, so ignored work or nested repositories cannot be removed first.
Manual jobs require `preserve` and a separate state location.
Only a verified complete reset discards failed attempts' identities while retaining
the baseline's authors.
New baselines record whether capture preceded the first attempt. A legacy baseline
without that evidence cannot clear unknown authorship; reset stops before changing
the checkout rather than treating already-committed legacy work as a clean base.
Use it only in a dedicated workspace. The baseline is invalidated with #6's repair
transaction; earlier implementation authors remain excluded during repairs too.

ACP uses the server-reported selection, checking it before every provider prompt.
API uses the public conversation registry completion callback, including future
sessions/auxiliary roles, and the response's `model` field. Configured LLM IDs
never substitute for response evidence. For API responses the transport prefix
(e.g. `openai/`) may be absent; other substitutions fail independent review.
The configured and effective profile/model, retained contributors and fallback
reasons appear in stage rows, status and PR/MR disclosure. Historical requested
IDs are migrated to `configured_model`; they cannot prove independence. Opening
an older database adds schema only. Owned execution reconciles retained history,
including proven empty API credential failures and documented review discards.
Each reset baseline uses only attempts through its capture; later unknown authors
do not contaminate an earlier proven baseline. Historical rows and counters remain
intact; unproven retained authors fail closed.
A rejected API model substitution remains unverified across retries while its work is
retained. Proven no-turn authentication/setup failures retain an empty contribution
ledger through cleanup and restart; ambiguous failures still retain an unknown author.

## Source evidence and untested provider payloads

Codex ACP 2.16.2 includes upstream
[PR #874](https://github.com/agentclientprotocol/codex-acp/pull/874): standard
ACP v1 terminal failures reject `session/prompt` with sanitized structured error
data rather than returning successful output. The factory's installed SDK still
defaults to adapter 2.2.2; the fix is not activated by updating this documentation.
The opt-in [released adapter contract](provider-failure-contract-plan.md) exercises
2.16.2 and app-server 0.179.0 through the real local SDK/executor and initial
Delivery path, using a loopback provider and fake SCM. It distinguishes a typed
503, an unclassified model failure, quoted outage text, and substantive rejection.
Provider failures retain repair receipts and the restart drain barrier. A typed
terminal error does not itself prove that a worker can no longer write.

This local contract does not establish remote typed-error propagation, remote
model identity, live provider availability, or safe replacement of an uncertain
worker. Retained malformed reviews still need audited recovery; #52, #16 and
#26 remain open. Do not erase their budgets or evidence to force a retry.

No real provider was contacted or intentionally exhausted. No live exhausted-
provider response or reset/Retry-After payload was available in sanitized logs.
The fake ACP cases are **source-derived protocol examples, not live captures**:

- [Codex ACP v2.2.2, CodexEventHandler.ts](https://github.com/agentclientprotocol/codex-acp/blob/v2.2.2/src/CodexEventHandler.ts)
  maps `usageLimitExceeded`, `rateLimitExceeded`, `serverOverloaded`,
  `internalServerError` and `flexUnavailable`. Its legacy prompt-error path uses
  `RequestError.internalError` with `data.message` and `data.codexErrorInfo`.
- [Claude ACP v0.99.1, acp-agent.ts](https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.99.1/src/acp-agent.ts)
  exposes categorical `data.errorKind` and failure detail through the internal-
  error path. Its usage detection imports `USAGE_LIMIT_ERROR_PREFIXES` from
  `@anthropic-ai/claude-agent-sdk`. The installed SDK **0.3.312** export was read
  locally; the exact prefixes are recorded in `fallback.py`. They are matched
  only against ACP exception detail, never ordinary agent output.

Reset-time and provider Retry-After parsing are deliberately **not guessed**.
The coordinator supports structured `ProviderFailure.reset_at` / `retry_after`
and tests their timing behavior; the installed adapters have no verified payload
mapping for these fields, so real failures use the configured cooldown/backoff.
Pin and test an actual sanitized response before adding such a mapping. Typed AIR
session-failure metadata from newer adapters also needs a public SDK error path;
the fixture tests exercise the legacy RequestError path currently exposed.

Credential-free checks cover SDK/ACP round trips, usage/outage/auth selection,
restart circuits, verified model identity, retained contributors, opt-in reset,
API per-call fallback/unknown failures/budgets, keyless profiles, status and PR
provenance. `test_sdk_fallback_contract.py` retains a strict xfail documenting the
raw SDK catch-all behavior; product tests verify the public adapter's guard.

Legacy stages that were already attempted retain an explicit unknown contributor
when their work is resumed. Learning the next agent's model does not identify the
original author, so independent review remains blocked. Reset may clear authors
only against an attributable baseline: an older baseline without evidence that it
predated the retained work cannot erase that uncertainty. Preserve the old job and
use a fresh isolated checkout and new job ID if a trustworthy baseline is absent;
do not clear contributor metadata to unblock review. Brand-new attempts and
explicitly discarded reviewer output use an empty ledger rather than unknown work.
