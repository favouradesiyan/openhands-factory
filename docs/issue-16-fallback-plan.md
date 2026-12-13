# Issue 16 — Save cooldowns on drain and preserve discovery failures

**Implementation spec for [#16](https://github.com/favouradesiyan/openhands-factory/issues/16), part of #1.** Planning baseline `a39a8f4`. Recovery checkout `4850a45` with OpenHands SDK and Agent Server 1.67.0.

An exhausted profile must stay unavailable to other jobs even when the current writer cannot safely hand off. A discovery failure must retain its verified cause and any evidence about who contributed. These are separate decisions. **A cooldown never authorizes a second writer.**

Deliver the factory changes below together. **Keep #16 open for isolated provider recovery** until the final end-to-end check passes. Stock 1.67.0 loses the evidence needed for that check. The worker protocol can preserve a classification it receives, but cannot recover one the server discarded.

## Scope and reuse

The [existing fallback design](fallback-sdk-prerequisites.md) and merged work in #24, #35 and #45 cover ordered profiles, role overrides, validation, doctor, fresh conversations, retained work, model provenance and dashboard display. Keep the public example and [standing model matrix](model-matrix.md) distinct. No changes to defaults, credentials, schema, operator codes or provider patterns.

| Reuse | Responsibility left to the factory |
| --- | --- |
| [OpenHands extensions](https://github.com/OpenHands/extensions/tree/main/skills) including `github-issue-to-pr`, `gitlab-issue-to-mr`, `jira-issue-to-pr`, `github-pr-reviewer` and `github-delivery-watchdog`, plus Canvas and Automations | Leave intake, scheduling, review and publication gates in place. Only the coordinator knows the job lease, writer state and retained contributors. |
| SDK `FallbackStrategy` for API calls, SDK ACP prompt retries and the existing retry-then-fallback loop | Preserve SDK retry ownership and API budget protection. Apply one existing ACP circuit policy at both exit points. |
| SDK `ACPAgent`, `Conversation`, Agent Server, `RemoteWorkspace` and existing disposable discovery sandbox | Select a serializable agent for discovery. Carry failure type and dispatch evidence across the factory's process boundary. |
| `acp_failure`, `ProviderFailure`, `model_proof`, contributor ledger, SQLite circuits, attempts, stage events, status and PR disclosure | Preserve verified evidence, restrict saved reasons and record a circuit even when no fallback was attempted. |

Crash-safe writer handoff stays with #26. Unattended acceptance stays with #8. No SDK fork, new remote service, log scraping or guessed reset-time or Retry-After mapping.

## 1. Record the circuit under the owning lease

In `coordinator.py`, keep the lease and contribution checkpoints in `_execute_stage`. After the API branch and before the existing initial-repair drain guard, compute the following decision once for a classified ACP failure. Use the existing retry count for this profile and repair revision.

| Evidence | Circuit |
| --- | --- |
| Typed `UsageLimit` | Open immediately when returned by the SDK. |
| Typed `ProviderUnavailable` | Open if non-transient, `sdk_retried` is true, or `retry >= retries`. |
| Retryable outage with coordinator retries left | No circuit yet. |
| Anything else | No circuit. Preserve existing actionable auth, launch and timeout handling. Unknown errors stay blocked. |

Use a finite future `reset_at` or the current time plus the profile cooldown. Validate timing values before arithmetic. Accept only finite, nonnegative numbers excluding booleans. Ignore invalid or overflowing values. A valid `retry_after` is a minimum wait for the existing exponential backoff. Keep the persisted retry schedule and avoid multiplying SDK retries.

In `state.py`, extract the circuit upsert from `StateStore.fallback` without nesting transactions. Preserve the maximum expiry. Pass the actual ownership tuple `(lease.job_id, lease.owner)` when a lease exists, including when the scan owns a different stage job. Keep unleased local execution supported.

* **Drain required.** If eligible, call `StateStore.trip_circuit`. Inside one `with self.db` transaction call `_owned(lease)` first, upsert the circuit, append one `circuit` attempt with profile, code and expiry, and emit one `circuit` stage event. Commit before raising the existing `WorkspaceDrainRequired` from the original cause. Preserve `dispatch_no_contribution`, `no_retained_work`, the durable drain marker and all prior history. No reset, wait, retry, replacement executor, repair receipt, `fallback` entry or change to `fallback_reason`. The same drain guard applies when no circuit is due.
* **Ordinary fallback.** Keep the existing safe reset or preserve policy and retry ordering. At fallback, call `_owned(lease)` inside the same transaction as the upsert, stage update, fallback attempt and event. Supply the classification separately from the display reason. Do not add a second circuit attempt.
* **Write failure.** Roll back the transaction. Propagate `LeaseLost` without terminal writes by the stale worker. Other write failures must stop dispatch and retain the uncertain-writer barrier. Never proceed on the assumption that a failed write made the workspace safe.

In `cli.py`, show `circuit` alongside `retry` and `fallback` in attempt history. Reuse the global active-circuit listing and dashboard. Leave existing skip text intact.

## 2. Restrict persisted provider reasons

In `fallback.py` and `coordinator.py`, derive new circuit reasons solely from the two eligible codes. Use fixed phrases `provider usage limit reached` and `provider unavailable`. Format ordinary fallback reasons as `<code>: <configured profile>: <fixed phrase>`. Keep retry JSON limited to its existing accounting fields and safe reason code. Remove `info or kind` interpolation from the outage message. An unrecognized value can otherwise leak when the other field matches.

Apply this to already constructed exceptions too. Before a terminal provider failure escapes to `execute_stage`, delivery or autofix, raise a safe copy with the same recognized type, code, validated timing, retry flags and contribution evidence. Keep the original only as an in-memory cause. Use a fixed generic reason for unrecognized provider data and never promote it to a quota or outage. Preserve existing typed transient retry fixtures and actionable non-provider recovery instructions. No raw provider text, event detail, exception representation or traceback in these records, including stage snapshots and exhausted-chain errors. No historical data rewrite.

## 3. Make discovery compatible with the pinned server

In `executors.py`, share the existing ACP command, provider, selected model and timeout arguments. Keep `VerifiedACPAgent` and all local selection and lease hooks on the local path. For **isolated ACP discovery only**, have `discovery._remote_turn` build the SDK's stock `ACPAgent` from those arguments. The stock request validator accepts `ACPAgent` and `Agent` and rejects the factory subclass. Do not relabel a serialized subclass. Preserve per-conversation secrets, API-key-only isolation, read-only source mount, fresh workspaces, deadline, EOF handling and process cleanup.

Use explicit remote dispatch state in `_drive`, `_drive_turn` and `_metadata`. Setup and `send_message` precede dispatch because the SDK sends `run=False`. Mark possible contribution immediately before calling `run()`, including a failed trigger. Never consult client `turn_started`, local selection fields or an exception's untrusted metadata to reverse that mark. Only verified pre-dispatch failures may report `contributed=False`. Once dispatch is possible, preserve an unknown contributor on failure, including post-turn validation failure. Do not expose the client model as proof.

This supersedes the remote ACP identity rule in the [issue 29 plan](issue-29-repair-plan.md). Require adapter-reported model evidence bound to the completed turn and conversation. Reject requested aliases, refreshed current_model_id and legacy acp-live proofs even on replay. SDK 1.67.0 exposes no equivalent of local VerifiedACPAgent's raw selection and update checks across this boundary. Leave isolated ACP proof absent and retain unknown authorship. The effective-model gate must block approval. Keep response-backed API proof and all independent-conversation and contributor checks.

## 4. Preserve only verified failure types

Keep the actual `_drive → _drive_turn → _classify` path. Inspect the typed original of `ConversationRunError` and the associated event before discarding context. Reuse `acp_failure` on genuine ACP request errors and preserve recognized typed provider failures. At worker setup, apply the same restricted classification to typed ACP exceptions raised before `_drive`. Preserve any explicit SDK retry flag. For a typed ACP prompt error use the existing in-turn rule for RPC `-32603`, even when the client agent flag is false. Never infer SDK retries merely from entering `run()`. Keep local ACP connection classification intact. A worker pipe failure, Agent Server connection loss or generic remote runtime exception alone cannot establish a provider outage.

Stock 1.67.0 renders a Claude quota `RequestError` and a `RuntimeError` containing its rendered detail as identical `ACPPromptError` events with classification `config`. It drops camelCase `codexErrorInfo` for message-bearing Codex fixtures. `RemoteConversation._handle_conversation_status` then wraps a `RuntimeError`. Neither the wrapped nor event-only path may infer quota or outage from **any** rendered detail, including a recognizable prefix, JSON, token suffix or 500-character truncation. Keep these cases blocking. Never synthesize a request exception from text.

Replace the code-only worker error with `("error", payload)`. Encode only known codes, an exact boolean `provider_failure`, and, for a verified ACP provider failure, exact booleans `transient` and `sdk_retried` plus optional validated `reset_at` and `retry_after`. Include `contributed` only as literal false with the pre-dispatch proof above. Exclude messages, raw event data, model names and arbitrary metadata. Preserve successful result transport.

The parent must validate the shape and ACP profile before reconstructing a fixed-message `ProviderFailure`. Require the typed marker, a recognized provider code and valid flags. Ignore invalid optional timing. Only literal false from a valid envelope can suppress unknown authorship. Ordinary blocked errors remain ordinary. Preserve known non-provider fallback codes. Bare provider strings, lookalike exceptions, malformed messages and unknown codes must block without retry or circuit. Use the existing `IsolationUnavailable` for invalid protocol input.

## Credential-free acceptance checks

Add `tests/test_fallback_boundaries.py` and extend the initial-repair, discovery provenance and autofix integration tests. Use file-backed SQLite, a controlled clock, fake ACP and fake workspace transport. Count executor construction as well as prompts.

1. **Before dispatch.** Under initial repair, a proven no-turn quota failure opens the primary circuit and completes on a fresh backup conversation. Assert one ordinary fallback, zero drain-only attempts, no unknown author, and correct requested and effective profile, model and reason in state, status and PR disclosure.
2. **After dispatch.** Write a sentinel file and fail with quota. Assert one executor, `WorkspaceDrainRequired`, unchanged partial tree and receipts, retained contributor evidence, one circuit attempt and event, and no new fallback reason or disclosure. Reopening and resubmitting the unsafe job still requires drain. Keep `test_initial_uncertain_attempt_stops_before_another_executor` passing.
3. **Restart.** Reopen the same database with a new coordinator and a separate eligible job. Assert zero primary calls, successful backup, active circuit in status and a skip detail containing `unavailable until` and ending in `(UsageLimit)`. The log need not contain the code `ProfileUnavailable`. Advance past expiry and assert primary selection. Test future reset, expired or malformed reset, configured cooldown and overlapping shorter cooldown.
4. **Retry ownership.** Under drain, a transient outage with one retry left opens no circuit. Zero retries left or SDK retries already applied opens one. All three stop after one dispatch. Outside drain, verify saved backoff and retry-after, restart during the wait, recovery on primary and exhausted retries before fallback. Retain the fake ACP SDK retry count.
5. **Ownership race.** Let the outer check pass, then expire or replace the owner before the write lock is acquired. Test both circuit paths, including a scan lease with a different job ID. Expect `LeaseLost` and no changes to circuits, attempts, stage events or fallback fields relative to transaction entry. Inject a failure after upsert and verify rollback and zero replacement dispatches.
6. **Sanitization.** Place a unique sentinel in an existing provider exception, fixture request message and unmatched `codexErrorInfo` beside matched `errorKind`. Exercise drain, retry where eligible, successful fallback and terminal exhaustion. Assert exact safe codes and phrases and absence of the sentinel from the worker error, SQLite dump, attempts, events, status, dashboard and generated PR body.
7. **Server request.** Capture the actual creation POST built by the SDK from `_remote_turn` at the HTTP boundary. In a fresh Python process importing only the stock server, validate the full JSON with `openhands.agent_server.models.StartConversationRequest.model_validate_json`. Assert stock ACP type, command, provider, model and timeouts, no embedded credentials and no initial prompt. The old subclass request must fail as a negative control. Verify local ACP still uses its verified subclass.
8. **Typed contract.** Drive a controlled conversation through real `_remote_turn`, `_drive`, classification, encoder and decoder. Supply genuine typed SDK originals using the Claude and Codex quota, overload and unknown fixture shapes. Assert both quotas yield `UsageLimit`, overload yields transient `ProviderUnavailable`, and the unknown error blocks. Assert SDK retry ownership for in-turn `-32603` and no such inference for setup or a different RPC code. This exercises a typed input contract only.
9. **Lossy SDK path.** Generate events with the installed SDK's ACP rendering and classification functions. Assert the identical Claude pair above, then use the actual remote status handler and real `_drive` for both. Repeat for a truncated 500-character detail beginning with the Claude prefix, flattened Codex quota and overload, spoofed JSON and token suffixes, policy refusal and event-only errors. No coordinator retry, fallback or circuit. A client flag left false during `run()` must still yield unknown contribution.
10. **Worker and independence.** Exercise `DiscoverySandbox.executor` with a controlled spawned worker, actual pipe, production encoder and parent decoder. A typed pre-dispatch hunter quota permits a proven backup and verified finding. Repeat for the verifier with a distinct backup model and conversation. Only the backup contributes. Positive backup cases require a controlled verified turn. Repeat with the real --accepted-alias fixture resolving to the hunter model and reject approval even if the completed SDK conversation reports the alias. A typed mid-turn verifier quota still opens the circuit, retains a null contributor and prevents approval with `ModelConflict`. Missing proof, a reported author model or reused conversation also blocks. Check setup, send failure, failed run trigger and oversized post-turn output separately. Reject bare codes, false markers, malformed flags, arbitrary codes and forged contribution values such as zero or a string. Ignore negative, boolean, infinite and NaN timing.
11. **Regression suite.** Rejected reviews, failed checks and blocked gates never change availability. Preserve auth recovery, timeouts, lease loss, partial-work policy, API SDK budget handling, ordered display and model disclosure. From the checkout-specific environment run the focused checks, then the full suite.

```sh
python -m pytest tests/test_fallback*.py tests/test_initial_repair*.py tests/test_autofix*.py \
  tests/test_discovery_provenance.py tests/test_provenance_lifecycle.py tests/test_acp_identity.py \
  tests/test_sdk_fallback_contract.py tests/test_api_fallback.py tests/test_delivery.py \
  tests/test_dashboard.py tests/test_docs.py
python -m pytest
```

## Remaining #16 closure check

Require a compatible SDK and Agent Server contract that identifies ACP failures **before rendering**, binds them to the current conversation and turn, and supplies a machine-readable class and retry ownership independent of error text. Validate that contract at both raised and event-only boundaries. Until then, ambiguous isolated failures remain blocked.

For closure require turn-bound adapter identity as well as failure evidence. Run the fake ACP adapter through the supported server request, server-side prompt, remote SDK client, spawned discovery worker, real pipe and coordinator. Inject neither a typed exception at the client nor a prepared payload. Verify a genuine quota persists a circuit and selects a permitted backup when safe, an outage respects retry ownership, uncertain verifier authorship still blocks, and a lookalike runtime failure does neither retry nor fallback. Record the tested versions. A passing protocol test alone cannot close #16.

## Documentation in the implementation PR

Update [usage](usage.md), [configuration](configuration.md) and [troubleshooting](troubleshooting.md) with circuit visibility, expiry, independent drain recovery and how to retry an ambiguous isolated failure after verifying availability or changing the role. Update [architecture](architecture.md), [security](security.md), [SDK prerequisites](fallback-sdk-prerequisites.md) and the [model matrix](model-matrix.md) with the request contract, evidence limits, sanitization and actual test coverage. Separate credential-free results from live provider, SCM and runtime acceptance. Real reset and Retry-After payloads remain unverified.
