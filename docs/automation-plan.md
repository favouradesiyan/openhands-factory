# Issue 8 implementation plan: independent packaging slice

This plan targets the existing CLI at f3ab934, which includes the merged #3, #4, #5, #6 and #12 work. It delivers the independent packaging phase of issue 8:

- a thin, Git-pinned plugin-spec script wrapper;
- poll and GitHub issue-event recipe templates;
- concise install and smoke documentation;
- credential-free tests.

Both the existing CLI and the wrapper call the same coordinator, SQLite database and reconciliation. The Automation run ID identifies one trigger attempt, and several attempts may map to one delivery.

**Phase limit.** In this phase the wrapper runs dry-run projects only. It refuses `publication = "enabled"` before it invokes the CLI. This deliberate gate stays in place until issue #26 provides positive runtime teardown and drain evidence and the pinned container/private-checkout pilot passes (see [Deferred checklist](#deferred-checklist-issue-26-and-pilot)). No configuration flag bypasses it. The trusted manual CLI is unchanged. Issue 8 remains open after this phase. Do not label the desktop flow production-ready, claim a release, or publish 0.0.1 (#21 is deferred).

## Reuse survey

| Existing component | Reused for | Not reimplemented |
| --- | --- | --- |
| [openhands-automation](https://github.com/OpenHands/extensions/tree/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/openhands-automation) (SKILL.md and `references/custom-automation.md`) | `.plugin/plugin.json` manifest (`automation.schema_version = "openhands.automation.plugin.v1"`, `entrypoint.runner = "script"`, `command`, `config_schema`), `POST /api/automation/v1/plugin-spec` (`plugin.source/ref/repo_path`, `config`, `trigger`, `timeout`), cron/event triggers, run history, and the script contract: `AUTOMATION_CONFIG_PATH`, `AUTOMATION_EVENT_PAYLOAD`, `AUTOMATION_RUN_ID`, `AUTOMATION_CALLBACK_URL`, and `AUTOMATION_CALLBACK_API_KEY` (Bearer). Callback body `{status, run_id, error?}`. | Scheduling, receipt storage, signature checks, delivery-ID deduplication, retries and the missing-callback watchdog. |
| [Automation dispatcher](https://github.com/OpenHands/automation/blob/ac58fe0bfac2f1b5add06dbd33e08e0445498981/openhands/automation/dispatcher.py) `_build_event_payload` | Envelope keys `trigger`, `trigger_payload`, `automation_id`, `automation_name`, and `event` (only on event runs). The fifth-review router probe showed that stored GitHub events keep `issue.labels[]` and drop the raw top-level `label`. | Event normalization. |
| [Automation verifier](https://github.com/OpenHands/automation/blob/ac58fe0bfac2f1b5add06dbd33e08e0445498981/openhands/automation/utils/agent_server.py#L259-L281) | A lost callback is resolved from the bash exit code: 0 → COMPLETED, nonzero → FAILED. | Run-status bookkeeping. |
| [agent-canvas-environment](https://github.com/OpenHands/extensions/tree/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/agent-canvas-environment), [openhands-api](https://github.com/OpenHands/extensions/tree/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/openhands-api) | Runtime-service discovery and separate Automation and Agent Server authentication in the install docs. The Agent Server runs the fetched entrypoint. | Service discovery and auth. |
| [software-factory](https://github.com/OpenHands/extensions/tree/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/software-factory), [interop.md](interop.md) | Label-admission convention. Each ready label has one publisher. `github-issue-to-pr`, `github-pr-reviewer`, `jira-issue-to-pr` and `github-delivery-watchdog` remain independent stations. | Any station. |
| SDK 1.67.0 Git fetch ([fetch.py](https://github.com/OpenHands/software-agent-sdk/blob/v1.67.0/openhands-sdk/openhands/sdk/extensions/fetch.py#L226-L235)) | Resolves the recipe pin. Git URLs are required because a plain path skips ref resolution. | Plugin fetching and caching. |
| Factory CLI and coordinator | Uses `oh-factory tick/submit/status/validate/doctor`, the TOML schema in `config.py`, SQLite claims, heartbeats, checkout locks and exact-SHA draft reconciliation. The coordinator remains the only owner of state. | Job engine, storage, leases and idempotence. |
| Evaluated and deferred to #26 | SDK `DockerWorkspace`, the Agent Server Docker runtime release API ([routers](https://github.com/OpenHands/software-agent-sdk/blob/v1.67.0/openhands-agent-server/openhands/agent_server/docker_runtime/routers.py#L378-L394)), the documented script secret lookup ([SKILL.md](https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/openhands-automation/SKILL.md#L94-L128)) and remote role conversations. | Issue 8 implements none of these. Issue 26 owns the runtime, teardown and credential handoff. |
| Manifest `dedupe.fields`, draft-test dispatch with `event_payload` | Not needed. Upstream delivery-ID deduplication and coordinator idempotence already give one draft, and draft-test dispatch is a manual diagnostic only. | — |

**New custom code and its justification.** OpenHands has no component that turns an Automation run into a factory invocation scoped to one project and one issue under the factory's invariants. The only new code is `plugins/oh-factory/scripts/run.py`, which uses only the standard library because it runs under the Agent Server's `python3`. It does four things:

1. validates the trusted install settings and envelope;
2. builds a fixed argv;
3. filters the child environment;
4. maps the CLI's existing output contract to one terminal outcome.

Everything else is configuration or documentation. The work makes no changes to `src/oh_factory`. #7 and #9 can add intake modes later as new `mode` values in the same wrapper without changing any shared code. #16 (draft PR24) is not assumed merged.

## Deliverables

1. `plugins/oh-factory/.plugin/plugin.json` uses the upstream schema with `runner: "script"` and `command: "python3 scripts/run.py"`, and declares no agent or LLM profile. Its `config_schema` is a closed object (`additionalProperties: false`) with these keys:
   - required: `mode` (`"poll"` | `"github-issue"`), `cli_path`, `config_path`, `project`, `state_db`, `workspace`, `repo` and `ready_label`;
   - optional: `pass_env` (an array of environment-variable names).
2. `plugins/oh-factory/scripts/run.py` implements the contract below.
3. `examples/automation/poll.json.in` and `examples/automation/github-issue.json.in` are plugin-spec request bodies with these fields:
   - `plugin.source = "https://github.com/favouradesiyan/openhands-factory.git"`;
   - `plugin.repo_path = "plugins/oh-factory"`;
   - `plugin.ref = "REPLACE_WITH_REVIEWED_40_HEX_SHA"`, an invalid sentinel;
   - `timeout = 1800`;
   - `config` placeholders.

   The poll recipe uses the upstream cron trigger with an explicit timezone. The event recipe uses `type: event`, `source: github` and `on: issues.labeled`. The filter matches the exact repository and checks `issue.labels[].name` for the configured ready label, including on stored events that lack a top-level `label`.
4. Docs:
   - a new `docs/automation.md` covering install, rendering, registration and the dry-run smoke procedure, with a prerequisite section;
   - a README pointer;
   - a new section in `docs/smoke-procedure.md`;
   - a note in `docs/model-matrix.md` that distinguishes the bundled adapter registry from the installed CLI (see Evidence).
5. `.github/workflows/ci.yml` adds `plugins/**` to the path filter so that a manifest-only change runs CI. The existing macOS/Linux matrix runs the new tests.
6. Tests are listed in [Credential-free tests](#credential-free-tests). The work adds no product-code changes, release workflow, tag or version bump.

## Wrapper contract

The wrapper validates everything in order before dispatch. Any failure is reported as FAILED and the CLI is never spawned.

1. **Python and install settings.** Require `python3 >= 3.11` for `tomllib`. Read the JSON at `AUTOMATION_CONFIG_PATH`. Reject unknown keys and wrong types. `cli_path` and `config_path` must be absolute regular files and must not be group- or world-writable, and `cli_path` must be executable. `state_db` and `workspace` must be absolute, and `state_db != ":memory:"`. `pass_env` must name only valid identifiers, and none may be on the deny list (step 5).
2. **Trusted TOML.** Parse `config_path` with `tomllib` and read only the keys that already exist in `config.py`: top-level `state_db`, plus `projects.<project>.scm`, `repo`, `ready_label`, `workspace`, `token_env` and `publication`. Require:
   - the project exists;
   - `scm == "github"` exactly, so a GitLab or unset project is rejected even when the repo and label match;
   - TOML `state_db` and `workspace` are absolute and equal to the install values, so the CLI and automation share one persistent DB and workspace;
   - the parent directory of `state_db` exists, and any existing DB is a regular file;
   - `repo` and `ready_label` equal the install values.

   Full schema validation remains the CLI's job.
3. **Phase gate.** Gate `publication = "enabled"` (default `"dry-run"`) with a fixed diagnostic that the operator can act on:

   > `oh-factory plugin: unattended write-enabled execution is gated until issue #26 runtime teardown evidence and the pinned pilot are accepted; set publication = "dry-run" or use the trusted manual CLI`

   This step spawns nothing. No install key, TOML key or environment variable overrides it, and the work adds no `desktop_vm` flag.
4. **Envelope and argv.** Parse `AUTOMATION_EVENT_PAYLOAD` as a JSON object.
   - **`poll`:** the envelope must have `trigger == "cron"` and omit `event`. Argv is `[cli_path, "tick", "-c", config_path, "--project", project]`.
   - **`github-issue`:** require `trigger == "event"`, `trigger_payload.source == "github"` and an `event` object with these properties:
     - `action == "labeled"`;
     - `repository.full_name` exactly equal to `repo`;
     - `ready_label` in `issue.labels[].name`;
     - `issue.number` a positive `int` (`type(n) is int and n > 0`, which rejects bool, float and string).

     Argv is `[cli_path, "submit", "-c", config_path, "--project", project, "--issue", str(n)]`.

   Run with `subprocess.run(argv, shell=False, stdin=DEVNULL, env=filtered, capture_output=True)` in the wrapper's process group (no `start_new_session`) so the Agent Server's timeout signal reaches the CLI. Event fields never reach argv except the validated integer.
5. **Child environment.** The child environment is an allowlist built from three sources:
   - base names: `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TMPDIR`, `TZ`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `CODEX_PATH` and `CODEX_HOME`;
   - the project's `token_env`;
   - `pass_env`.

   A deny list always wins. It covers `AUTOMATION_*`, `OH_SESSION_*`, `SESSION_API_KEY`, `AGENT_SERVER_URL`, `SANDBOX_ID`, `OPENHANDS_CLOUD_API_URL` and the key aliases `LOCAL_BACKEND_API_KEY`, `OPENHANDS_AUTOMATION_API_KEY`, `OPENHANDS_API_KEY` and `OPENHANDS_CLOUD_API_KEY`. Allowlisted values identical to denied values are dropped. The existing coordinator separates publisher variables from role variables.
6. **One terminal decision.** The wrapper decides the outcome once from the CLI exit code and its stdout. It ignores SDK banners and accepts only these exact lines:
   - the no-claim line `No eligible unclaimed issue`;
   - exactly one status line matching `^<project>:issue-<n> <status>$`, where for submit `<n>` must equal the requested issue.

   | Mode | CLI result | Outcome | Wrapper exit |
   | --- | --- | --- | --- |
   | poll | exit 0, no-claim | COMPLETED (idle) | 0 |
   | poll / submit | exit 0, `dry-run` for the expected job | COMPLETED | 0 |
   | submit | exit 0, no claim | FAILED with the lease expiry retry hint | 1 |
   | any | `waiting`, `pending`, `feedback`, `repairing` or `blocked` | FAILED with status and `oh-factory status --job-id` hint. The CLI exits 2 for `blocked`. | 1 |
   | any | `published` (impossible behind the gate) | FAILED `gate violated` | 1 |
   | any | nonzero exit, malformed or duplicate lines, exception | FAILED fixed message | 1 |
   | any | validation failure (steps 1, 2 and 4) | FAILED fixed message | 2 |
   | any | phase gate | FAILED gate diagnostic | 3 |

   The wrapper then attempts one `POST AUTOMATION_CALLBACK_URL` with `Authorization: Bearer …`, body `{"status": OUTCOME, "run_id": AUTOMATION_RUN_ID, "error": FIXED_MESSAGE?}` and a 10-second timeout. Redirects are left untouched. Connection refusal, timeout, an HTTP error and a successful acknowledgement all preserve the exit code. The watchdog records FAILED from a nonzero exit if it misses the callback.

   Stdout contains only one fixed summary line with the mode, project, issue, outcome and job ID. It never echoes child output, secrets or the raw event. If the Agent Server kills the wrapper (TERM/KILL), no callback is sent and the verifier maps the signal status to FAILED.
7. **Recovery after FAILED.** Inspect `oh-factory status -c CONFIG --job-id PROJECT:issue-N` and the run history. After the worker exits, or the lease expires and teardown is positively established, let the poll recipe reclaim the issue or replay the same event with a new delivery ID. Coordinator reconciliation keeps one job and one draft. Issue #26 owns detached-writer recovery after a timeout.

## Recipes and pin

The operator renders recipes from the reviewed commit that contains the plugin using the guarded command in [the install guide](automation.md#register-the-pinned-dry-run-recipes). Before registration:

- check that the SHA is 40 hex characters;
- verify that the commit contains `plugins/oh-factory/.plugin/plugin.json` and `scripts/run.py`;
- fetch from the recipe URL and confirm that the resolved commit equals the SHA.

The render command requires a full lowercase SHA and the recipe's Git URL. SDK fetch and plugin preflight reject a missing commit or a commit without the manifest. Local rehearsal may use a `file:///abs/repo` Git URL. The trusted root renders the final bodies once the reviewed commit is fetchable and records the render command and pin. Install the CLI from the same SHA.

## Install and smoke

[The operator guide](automation.md) uses the same reviewed SHA for the Git plugin and the CLI
installed on macOS or Linux. It covers runtime service discovery, separate Automation and Agent
Server authentication, pin and timeout readback, and the ordered dry-run smoke. Use a dedicated
sandbox with a read-only token supplied by the trusted runner. Keep the dry-run config stable
while work is active, and use a separate config for the zero-dispatch gate check.

Use issue A to attribute the first run to the installed event recipe, then replay it and compare
the job ID, reviewed SHA and stage attempts. Use issue B for CLI and poll overlap. A raw draft
dispatch works as a diagnostic on a server with the built-in event source configured. The pinned
plugin and actual webhook path still need desktop verification.

## Credential-free tests

Tests use fixtures, temporary directories and loopback callbacks. They make no external network calls. Run them with `./.venv/bin/python -m pytest`. See `tests/test_automation_wrapper.py` and the retained prerequisite probes.

| Test | Required assertions |
| --- | --- |
| Manifest and templates | The manifest JSON matches the upstream keys and the closed `config_schema`. Both templates parse, carry the sentinel, the HTTPS Git source, `repo_path` and `timeout == 1800`, and the event filter shape. |
| Pin enforcement (SDK fetch) | A temporary Git repo contains the real manifest and script at A. The SDK resolves both recipes using `file://` and returns A's bytes with cold and warm caches after the working tree is dirtied and the branch advances to B. The SDK rejects a nonexistent SHA. The render command rejects floating refs, bare paths and the sentinel. |
| Installed import | Build the wheel, install it in a temporary venv, and from an unrelated CWD run `oh-factory --help` and `validate` on an absolute TOML. Run the fetched `run.py` from an unrelated CWD. |
| Argv and validation | Use a stub CLI that records argv. Assert the exact tick and submit argv, with no shell and no interpolation. For each of the following, assert zero dispatch and exit 2: relative or missing or writable config or CLI, `:memory:` or mismatched `state_db`/`workspace`, wrong repo or label, unlabeled action, `issue.number` of `True`, `0`, `-1`, `"3"` or `3.0`, a missing or non-object event, an event in poll mode, and unknown install keys. |
| GitLab alias | A `scm = "gitlab"` project and an unset `scm` project, each with the same repo and ready label, produce zero dispatch and exit 2. |
| Phase gate | With `publication = "enabled"`, both modes produce zero dispatch, exit 3, the exact diagnostic and one FAILED callback. No install key, TOML key or environment variable bypasses the gate. Replaces the earlier `desktop_vm = true` expectation. |
| Environment filter | Inject canaries in `AUTOMATION_*`, `SESSION_API_KEY`, `OH_SESSION_API_KEYS_0`, `AGENT_SERVER_URL`, the raw event, and a `pass_env` alias whose value equals a denied secret. The stub child's environment, the wrapper stdout/stderr and argv contain none of them, while `token_env` and allowed `pass_env` names pass through. A `pass_env` entry that names a denied variable is rejected with exit 2. |
| Terminal decision and callback | Exercise each CLI outcome with HTTP 200, HTTP 500 and refused connections. A busy submit also exercises a stalled callback and an HTTP redirect. Assert one POST with Bearer auth, the run ID and outcome when the receiver is reachable, and the same exit code across callback outcomes. |
| Same coordinator, idempotent replay | `tests/fixtures/automation_cli_shim.py` invokes the real CLI and coordinator with fixture roles and a file-backed fake SCM. A busy submit fails, then the same event reclaims the expired fixture lease. Two successful runs use one job with unchanged stage attempts. CLI status reads the same job. The trusted CLI in enabled mode records one push and one draft across repeated submissions, complementing `test_first_targeted_submit_publishes_before_replay`. |
| Retained evidence | `test_automation_timeout.py` waits for a live writer within 20 seconds of startup before observing the real 30-second Agent Server timeout during ACP and during the check, with the canary growing after return. ACP must first demonstrate more than two seconds of turn activity. `test_automation_remote.py` and `test_feature_can_retry_after_spawned_delivery_worker_dies` also remain prerequisite evidence. These tests document the open #26 problem, not safe drain. |

## Evidence: observed vs unperformed

**Packaging handoff, local and credential-free.** The wheel was built offline and installed
into a clean virtual environment on the existing macOS arm64 host. The installed CLI ran
`--help` and validated the absolute sandbox TOML from outside the checkout. The pinned
Automation code parsed both requests and accepted the manifest, config and script entrypoint
from a temporary Git source. Its event matcher accepted the exact repository and ready label.
The recipe renderer rejected a floating ref, the placeholder and a bare checkout path.

The real CLI/coordinator fixture recovered an expired lease, processed the same dry-run event
twice with one set of stage attempts, and read the same state through CLI status. The trusted
CLI in the fixture then published and replayed the same issue with one push and one fake draft
at the reviewed SHA. The plugin's enabled-publication path remained gated.

The credential-free full suite reported 619 passed and one opt-in live smoke skipped. The retained
timeout probes passed. The earlier intermittent check-timeout failure had no captured assertion
and did not recur in this handoff, so its cause remains unconfirmed.

**Observed on this macOS arm64 worktree on 2026-12-10 (credential-free):**

- **Full suite.** The suite passed with 522 tests and two skips (the opt-in live smoke and the pending wrapper).
- **Plan revision runs.** After this revision the full suite was run twice; the four skips are the live smoke and the three wrapper tests awaiting `run.py`.
  - First run: 521 passed. `test_agent_server_timeout_during_delivery[check]` failed once under load.
  - Second run: 522 passed.
  - Focused reruns of the timeout tests: 3 passed, twice.

  The post-return canary assertion is retained for subsequent reproduction and issue #26.
- **Offline wheel.** The f3ab934 wheel installed offline into a clean venv and validated `examples/github.toml` from outside the checkout.
- **SDK pin.** SDK Git-URL fetch ignored a dirty tree and rejected an all-zero SHA with cold and warm caches. A plain path returned `resolved_ref=None`.
- **Agent Server timeout.** Agent Server 1.67.0 timeouts returned after about 10 seconds while a separate-session ACP or check writer kept writing. This open prerequisite gates enabled execution.
- **Router probe.** A signed SQLite router probe produced one, zero and one runs for the original delivery, a same-ID replay and a new-ID replay.
- **Busy submit.** The CLI's busy submit exited 0 with the exact no-claim line, and the verifier mapped exit 0 to COMPLETED and exit 1 to FAILED.

**Historical self-use.** Factory work produced PRs 13, 17, 18, 19 and 20. Draft PR24 at 56dfeb5 was independently reviewed, is not merged and is not assumed.

**Native models.** Tested native models are gpt-6.1-sol and gpt-6-astra. ACP 2.2.2 bundles Codex CLI 0.160.1, whose registry omits 6.2. The trusted launcher sets `CODEX_PATH` to the installed CLI 0.175.0, and the operator verified the effective IDs gpt-6.2-sol and gpt-6.2-astra through ACP control-plane selection with zero inference prompts. That check exercised model selection, not a completed turn. Do not describe 6.2 as globally unsupported.

**Shared state.** The launchd dashboard and workers use the operator's shared database outside this worktree. All tests in this handoff use disposable state.

**Not performed, and not claimed:**

- a fresh Mac or Linux VM install;
- an authenticated desktop plugin-spec registration or run;
- real GitHub webhook delivery;
- Docker or container teardown;
- the live sandbox pilot;
- the subsequent repo dogfood run;
- 6.2 inference turns.

## Deferred checklist (issue #26 and pilot)

The gate lifts only after all of these are observed and recorded:

- [ ] #26: positive teardown and drain evidence for ACP and check descendants after an Agent Server timeout, including the canary stopping after return and the Feature shared-owner fence. The existing timeout tests flip from evidence of an open problem to a passing guard.
- [ ] #26: a reproducible pinned image or build with the Agent Server, adapter, native CLI and check tools; an in-container preflight of the binaries and writable mounts; a guest service launch configuration; and an evaluation of the Docker runtime release API versus `DockerWorkspace` with verified removal.
- [ ] #26: a scoped publisher credential source (documented secret lookup or a trusted launcher) that ordinary Bash on the Agent Server cannot read, private checkout seeding with host-staged fetch and credential-free import, and tests for both.
- [ ] #26/pilot: remote role evidence (effective `current_model_id` before teardown, `delete_on_close=False`, a ModelConflict gate) and the reviewed bundle handoff across the container boundary.
- [ ] Pilot: a pinned container plus private-checkout sandbox run inside the measured 1,800-second window, with recorded timings.
- [ ] Fresh Mac and fresh Linux VM installs following `docs/automation.md`.
- [ ] Desktop sandbox: the installed event recipe publishes issue A first, then same-ID and new-ID replays keep one draft; poll and CLI overlap on issue B; a real GitHub delivery is observed.
- [ ] Repo dogfood: one maintainer-selected small issue completes through the factory after the pilot, with observed results recorded.

## Finding-to-plan/test resolution checklist

| Finding | Resolution in this phase | Test or owner |
| --- | --- | --- |
| R1.1 Enforceable Git pin | Recipes, pin rules and SDK resolution | Pin enforcement test |
| R1.2 Busy submit and recovery | Busy submit is FAILED with exit 1, and wrapper contract step 7 covers recovery | Terminal decision; existing busy test; same-coordinator replay |
| R1.3, R2.2 Deadline budget | `timeout = 1800` with readback; ACP `prompt_timeout` is an inactivity limit; the wall-clock fit is measured in the pilot | Template test; pilot item |
| R2.1, R3.1 Detached writers and teardown proof | Enabled execution is gated; the timeout tests are retained as evidence | Phase gate test; #26 |
| R3.2 Feature shared owner | Deferred, as it needs no wrapper change | Retained Feature test; #26 |
| R3.3, R4.2, R5.1 Event payload, attribution and installed event recipe | The envelope comes from upstream, draft-test dispatch is diagnostic only, and the dry-run smoke uses an ordered A-then-replay sequence. Live webhook delivery is pending | Argv and validation; desktop sandbox item |
| R4.1 Supported desktop topology | Deferred, with no desktop write path in this phase | #26 |
| R5.2 Failed outcome with a lost callback | One terminal decision, and a nonzero exit regardless of the callback | Terminal decision; busy-refused test |
| R5.3 Effective model and history | Not used by the wrapper | Retained remote test; #26/pilot |
| R5.4 Bundle handoff | No container publication in this phase | Retained remote test; #26/pilot |
| R6.1 Reproducible desktop setup and in-container preflight | Docs cover CLI install and dry-run registration only, marked unverified | #26 |
| R6.2 Publisher credentials and private checkout | No credentials in config, recipes or prompts; read-only sandbox token for dry-run; scoped handoff deferred | Environment filter; #26 |
| R6.3 GitHub events must use GitHub projects | `scm == "github"` is required before dispatch | GitLab alias test |
| R6.4 Docker runtime release API | Evaluated in the reuse survey and assigned | #26 |
| Operator scope: `desktop_vm` flag | Removed, and the planning test is revised to the gate | Phase gate test |
