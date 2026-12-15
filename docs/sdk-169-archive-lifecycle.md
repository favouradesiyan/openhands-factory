# SDK archive and worker handoff (1.69.0 and 1.71.1)

**Keep [#26](https://github.com/favouradesiyan/openhands-factory/issues/26) and
unattended delivery under #8 blocked.** In two controlled HTTP interleavings,
archive returned 200 with a replacement runtime already registered. After a
simulated restart with failed cleanup, archive also returned 200 without a stop
attempt. The caller cannot distinguish that case from a successful stop using
the returned runtime information. Passing these tests reproduces the failures.

## SDK 1.71.1 recheck — 15 December 2026

The [1.71.1 release](https://github.com/OpenHands/software-agent-sdk/releases/tag/v1.71.1)
at [f3a055dbfb1b66857bf2a2c1bff37ce129989d0a](https://github.com/OpenHands/software-agent-sdk/tree/f3a055dbfb1b66857bf2a2c1bff37ce129989d0a)
**does not resolve the handoff blocker**. All eight existing offline scenarios
passed against the published packages, reproducing the same failures:

- H2a and H2b returned archive HTTP 200 with generation B already registered
  and simulated running, including at the instant archive returned.
- H3a returned HTTP 200 after failed startup cleanup, with no stop attempt and
  generation A still simulated running.
- H4 retained A after a failed stop. H5 recovered the archive marker after a
  lost response, but supplied no activation-specific stop evidence.

Compared with 1.69.0, the Docker registry is unchanged. The router changes
remove a reactions feature gate; the conversation-service changes compose
reasoning-effort metadata. Neither changes archive admission or teardown.
The original 1.69 observations and source references below remain historical.
This recheck uses the same probe, with an exact version-to-environment allowlist;
it adds no new runtime implementation and changes no factory dependency pins.

Verification: Python 3.13.7; all four OpenHands packages 1.71.1; LiteLLM
1.108.30; HTTPX 0.29.0; FastAPI 0.168.1; pytest 9.2.0. All nine installed
source files listed below matched the pinned checkout byte for byte. The probe
collected and passed 8 tests (15.71 s), with no unexpected I/O. Both invalid
environment controls refused collection before importing OpenHands or LiteLLM.
The separate factory environment (Python 3.12.16, SDK 1.67.0) passed all 24
documentation tests and skipped the version-gated probe as intended.
The full dependency freeze and verbose observations were retained locally at
`/private/tmp/factory-issue46.u3nkHmBk/sdk171.freeze` and `observations.log` in
the same directory. These temporary artifacts are not required to reproduce it.

This remains a scripted command-boundary experiment, not live Docker shutdown
acceptance. Keep #26 and unattended delivery blocked pending the guarantees in
“Decision for #26”; a package upgrade alone does not establish them.

## Decision for #26

| Required guarantee | Assessment |
| --- | --- |
| Previous workers cannot continue writing | **Unestablished.** H1 stopped a known generation at the command boundary. H3a missed it entirely. H4 retained it after failure. No Docker process or checkout writes were measured. |
| No delayed or concurrent recreation | **Failed.** H1 refused requests arriving after persistence. H2a and H2b admitted competing HTTP requests across teardown. H2c isolates the registry behavior. |
| Shutdown identifies the exact activation | **Absent.** The public conversation ID and archive timestamp identify no stopped generation. H1, H3a and H5 yielded the same runtime information despite different stop histories. |
| ACP, API, checks and Git writers are covered | **Outside this boundary.** Current host-side writers need containment together with the role commands. |
| Uncertain teardown stays blocked across restart | **Unestablished.** H3a allowed success after lost ownership. H5 recovered a marker by retry, without independent evidence of shutdown. An expired lease or released coordinator lock cannot supply it. |

No archive result alone authorizes reuse, including HTTP 200. Treat failure,
timeout and lost responses as unresolved too. Preserve the checkout, job
identity, artifacts, attempt history and unknown authorship. Require an
independently verified drain and operator recovery for the exact operation
before reuse. Never auto-enroll or reset legacy workspaces.

## Observed in the offline probe

[Eight tests](../tests/test_sdk169_archive_contract.py) use the real Docker-mode
execution routes in upstream order, domain error handling, provisioning,
stores, server context, registry and conversation service. HTTPX calls FastAPI
in process. Each test provisions a new synthetic identity before seeding the
catalog and base state following upstream `tests/agent_server/docker_runtime/test_routes.py:366–505`.
Only the fixture initializes these files. Subsequent archive writes use the
public route. Reads of the marker and registry are test observations only.

Paths below are relative to `/api/conversations/{id}`. Each test first obtained
generation A via `POST /runtime/reprovision` (200). A and B are fixture IDs.
The builder returns upstream `ConversationContainer` instances. A locked
recorder checks exact Docker argv and supplies command results, including
those used by the real `stop()` and `is_running()`. Running and stopped below
describe this simulation. All observations precede fixture shutdown.

| Case | Observed result |
| --- | --- |
| H1 · normal | `POST /archive` returned 200 and persisted `archived_at`. One successful stop of A. Subsequent reprovision, `GET /run` and same-ID `POST /api/conversations` each returned 409. No forwarding or second build. |
| H2a · during stop | A's stop thread signaled entry and waited. A competing reprovision read the real marker check as false and entered the outstanding stop event's real wait before release. Both HTTP requests returned 200. |
| H2b · before persistence | After A stopped and the real catalog refresh completed, archive paused. Reprovision saw no marker, returned 200 and registered B before archive resumed. Archive then wrote the marker and returned 200. |
| H2c · internal diagnostic only | Direct `registry.get_or_create(id)` built and registered B after normal archive with a persisted marker. This bypasses HTTP admission and does not contradict H1. |
| H3a · restart, failed listing | A fresh registry and service shared paths, owner and cipher with the original. Startup logged “Failed to list stale conversation containers” and continued. Archive returned 200 with the marker, zero stop attempts and A still simulated running. |
| H3b · cleanup control | Same restart setup. The scripted listing returned A and removal succeeded. Archive returned 200 with the marker and zero stop attempts. Only the simulated running set became empty. Both registries shut down after observation in each restart test. |
| H4 · stop error | `docker stop A` exited 1. The real stop raised `Failed to stop conversation container: daemon refused to stop fixture A`. Archive returned 500 without a marker. A stayed registered. Reprovision inspected A, got `true` and reused A (200). |
| H5 · lost response | The ASGI transport finished and consumed a 200 before raising a synthetic client `ReadError`. Retry returned 200. The persisted marker and all response fields except the excluded `updated_at` matched. The total remained one successful stop of A. |

The public response is `ConversationInfo` with `id`, `archived_at`, `updated_at`,
conversation details and `runtime_info`. H5 emits the full field list. There is
no activation ID, stop receipt or distinction between stopped and unknown.
H1, H3a, H3b and both H5 responses reported
`{"runtime_status":"missing","can_resume":true,"runtime_error":null}`.

### Race observations

The archive coroutine captured its first snapshot immediately on HTTP return,
before yielding. The second snapshot followed completion of both requests.
Selected JSON fields from the verbose run follow.

```json
[
  {
    "case": "H2a", "checks": [false], "waited": true,
    "at_archive_return": {"status":200,"runtime":{"runtime_status":"available","can_resume":true,"runtime_error":null},"registered":["B"],"pending":false,"stopping":false,"built":["A","B"]},
    "after_settle": {"competitor":200,"archived_at":"2026-12-13T07:21:57.918072Z","registered":["B"],"running":["B"],"pending":false,"attempts":["A"],"stopped":["A"],"unexpected":[]}
  },
  {
    "case": "H2b", "checks": [false], "waited": false,
    "at_archive_return": {"status":200,"runtime":{"runtime_status":"available","can_resume":true,"runtime_error":null},"registered":["B"],"pending":false,"stopping":false,"built":["A","B"]},
    "after_settle": {"competitor":200,"archived_at":"2026-12-13T07:21:57.934817Z","registered":["B"],"running":["B"],"pending":false,"attempts":["A"],"stopped":["A"],"unexpected":[]}
  }
]
```

Both replacements had completed registration by the response in this run.
A pending start would indicate outstanding work. Registration after the
response would still violate handoff if the request had already been admitted.
The tests require a running B at settlement. They use bounded events and a
task group, without timing guesses.

Selected restart and retry observations show why retry cannot establish ownership.

```json
[
  {"case":"H3a","archive":200,"warning":true,"commands":[["docker","ps","-aq","--filter","label=ai.openhands.runtime-owner=68df66d1c8e6201ff81d7b42"]],"running":["A"],"attempts":[]},
  {"case":"H3b","archive":200,"warning":false,"commands":[["docker","ps","-aq","--filter","label=ai.openhands.runtime-owner=6fe59f6ab4585acc34ede8d8"],["docker","rm","-f","A"]],"running":[],"attempts":[]},
  {"case":"H5","server":200,"client":"ReadError","retry":200,"marker_before":"2026-12-13T07:21:58.028940Z","marker_after":"2026-12-13T07:21:58.028940Z","stops_before":["A"],"stops_after":["A"]}
]
```

The owner label varies with the temporary paths between tests. Each restart
pair used the same owner.

## Source-inferred findings

The supplied [v1.69.0 release](https://github.com/OpenHands/software-agent-sdk/releases/tag/v1.69.0)
of 12 December 2026 includes [archive change #4999](https://github.com/OpenHands/software-agent-sdk/pull/4999).
The clean checkout at `/private/tmp/factory-sdk169-source` and the peeled tag
both resolved to [fc1719954702f65c97f9eb8d36fc93f5d3b88e57](https://github.com/OpenHands/software-agent-sdk/tree/fc1719954702f65c97f9eb8d36fc93f5d3b88e57).
Paths in the table are relative to `openhands-agent-server/openhands/agent_server/`.

| Source | Relevance |
| --- | --- |
| `docker_runtime/routers.py:85–115,254–293,419–468` | Admission checks the marker before entering the registry. Archive stops, refreshes, persists, then returns runtime information. Reprovision avoids the inner HTTP client. |
| `docker_runtime/registry.py:88–105,130–157,182–234,313–335` | Stop and inspect are synchronous. Startup lists by path-derived owner and attempts removal. Failed listing only warns. Persisted event reads precede proxy routing, so H1 uses `/run`. |
| `docker_runtime/registry.py:380–435,448–539` | Admission loops after a stop wait and can start asynchronously without rechecking archive. Stop handles known containers and starts. An empty registry can succeed without Docker. Stop errors propagate. |
| `conversation_service.py:1114–1136,2264–2308` | Refresh and archive use separate lifecycle sections. The atomic metadata write preserves the original archive time on retry. |
| `docker_runtime/provisioning.py:42–56,108–150`, `persistence/store.py:1068–1071,1119–1124` | Provisioning requires a cipher and rejects existing local state without an identity. Paths depend on persistence settings. |
| `config.py:450,481–495,558–568,676–694`, `api.py:864–873,1096`, `server_context.py:45–78`, `docker_runtime/proxy.py:92–159` | Docker mode, positive or disabled TTL, ambient configuration at import, domain handler, real context and separate forwarding client determine the harness and isolation. |

Factory base `lifecycle/issue-46` at `a39a8f4dceb356c3c9b076caec8fd9cafa359ca1`.
The supplied #26 snapshot `/private/tmp/factory-issue26.json` had SHA-256
`441f54c18b57c6a3909e096ddf43d63970918e7231a2528569b457516be4bd5b`.
It describes a detached ACP writer surviving coordinator failure. The earlier
`/tmp/issue26-next-prerequisite.md` covered SDK 1.67 runtime DELETE, which
could return 204 without ownership and allowed recreation. H1 shows the
specific improvement provided by archive.

[API and ACP executors](../src/oh_factory/executors.py#L492) (lines 492 and
575–576) pass local workspace paths. [Checks](../src/oh_factory/delivery.py#L919)
and [checkout Git](../src/oh_factory/scm.py#L94) launch host subprocesses.
Archiving a Docker conversation cannot establish shutdown of those writers.

The extensions survey at `c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8` covered
`github-issue-to-pr`, `github-pr-reviewer`, `gitlab-issue-to-mr`,
`jira-issue-to-pr`, `github-delivery-watchdog` and `openhands-automation`.
They cover intake, review, publication checks and scheduling. None supplies
activation-specific shutdown evidence. New code is confined to this probe
because the upstream tests do not exercise these handoff interleavings.

## What would allow handoff

1. **Upstream prerequisite.** Establish a durable admission barrier before
   teardown. Hold it through stop, refresh and durable persistence, including
   across restart and failed writes. Reject or drain already admitted and
   pending operations. Revalidate after waiting and immediately before creation
   and registration. A marker alone cannot cover H2b. Prevent delayed requests
   or unarchive from resurrecting retired activations.
2. **Upstream evidence.** Fail closed if startup cannot verify ownership or
   removal. Supply durable evidence for the exact activation distinguishing
   confirmed stop, missing ownership and failure, recoverable after response
   loss. These are requirements for upstream, with no tracker change here.
3. **Factory integration once supported.** Persist operation ownership before
   creation. Use one Agent Server-owned Docker conversation per managed worker
   operation. Use SDK `RemoteWorkspace(runtime_conversation_id=…)` for scoped
   commands and files. Run existing executors through a thin in-container
   command preserving model evidence and independence checks. Contain checks
   and agent-influenced Git under the same ownership rules. Keep the factory
   database and publisher credentials outside. Use no private storage access
   or parallel Docker controller.
4. Persist archive intent before teardown. Treat archive as a candidate request.
   SDK `release_runtime()` uses separate runtime DELETE
   (`openhands-sdk/openhands/sdk/workspace/remote/base.py:161–163` and
   `remote_workspace_mixin.py:87–98,205–221`). Require the durable shutdown
   evidence before authorizing the next operation.

**Suspected, untested interleavings.** A crash or persistence failure after
stop could leave admission open. Delayed requests after unarchive may target
a retired operation. Neither scenario was injected. H2a and H2b were reproduced.

**Unverified without live acceptance.** The fixture cannot demonstrate detached
process termination, absence of bind-mount writes during or after stop, actual
daemon removal, daemon failures, a real server crash, elimination of independent
host writers or the frequency of either race. A future disposable Docker pilot
must monitor a detached checkout-writing canary, exercise timeout, cancellation,
failed teardown, restart and delayed admission, then demonstrate a normal
successor handoff with no later writes from the old generation. This investigation
does not complete #26 or enable unattended publication.

## Reproduction and check record

On macOS with Python 3.13.7, pip installed published wheels in a fresh probe
environment and this checkout editable in a separate factory environment.
Both installations resolved successfully. Both freezes reported HTTPX 0.29.0,
FastAPI 0.168.0 and pytest 9.2.0. The four OpenHands packages were all
1.69.0 with LiteLLM 1.108.30 for the probe and all 1.67.0 with LiteLLM
1.108.31 for the factory. The factory pins remain `>=1.67,<1.68`.

- **Identity** — all nine files listed in the comparison below were present
  and byte-identical to the pinned source.
- **Probe** — 8 collected, 8 passed, 0 skipped (6.21 s). Five separate repeats
  each passed all 8 with the same substantive results (3.79, 2.95, 2.86, 2.84
  and 3.59 s). No unexpected I/O was recorded.
- **Isolation** — both invalid sanitized runs produced the expected unsafe
  environment collection error (pytest 9.2.0 status 2). Neither imported
  OpenHands or LiteLLM. Only the factory wrapper normally sets `OH_FACTORY_LIVE=0`.
- **Factory** — 23 documentation tests passed, 1 module skipped. The skip reason was
  `archive probe requires openhands-agent-server==1.69.0 (found 1.67.0)`.
  The editable import resolved into this checkout's `src`.

Only the new probe and documentation checks ran in the factory environment.
The full suite was excluded because [remote automation](../tests/test_automation_remote.py#L32)
starts a local Agent Server and both that test and
[timeout automation](../tests/test_automation_timeout.py#L34) replace child
environments, dropping the parent's offline settings. Broader coverage needs
independent subprocess isolation. No model, tracker, SCM or live runtime
acceptance was attempted.

Run the blocks in order in one Bash shell from this checkout with the supplied
read-only SDK tree. Only package acquisition needs index access. LiteLLM
1.108.30 checks production mode before dotenv loading (`litellm/__init__.py:30–31`)
and the local-map flag before remote fetching
(`litellm/litellm_core_utils/get_model_cost_map.py:683`). Set both before Python
starts. The probe validates an environment allowlist and resolved paths, then
guards socket connections, resolution and subprocesses before SDK imports.
It blocks forwarding and inner HTTP separately. Guard hits fail teardown
even if upstream handles the exception. The only cipher key is random test
material generated in memory.

### Create and populate the two environments

```bash
set -euo pipefail
CO="$(pwd -P)"
# Latest recheck. For the historical run use the alternative values below.
SDK=/private/tmp/factory-sdk171-source
REV=f3a055dbfb1b66857bf2a2c1bff37ce129989d0a
SDK_VERSION=1.71.1
VENV_NAME=sdk171
# SDK=/private/tmp/factory-sdk169-source
# REV=fc1719954702f65c97f9eb8d36fc93f5d3b88e57
# SDK_VERSION=1.69.0
# VENV_NAME=sdk169
ROOT=$(mktemp -d /private/tmp/factory-issue46.XXXXXXXX)
V="$ROOT/$VENV_NAME"
FV="$ROOT/factory"
PY="$(command -v python3.13)"
PROBE="$CO/tests/test_sdk169_archive_contract.py"
test "$(git -C "$SDK" rev-parse HEAD)" = "$REV"
test "$(git -C "$SDK" rev-parse "v${SDK_VERSION}^{commit}")" = "$REV"
test -z "$(git -C "$SDK" --no-optional-locks status --short)"
mkdir -p "$ROOT"/{probe,factory-check,install}/{home,tmp,persist,work}
COMMON=(env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin
  LITELLM_LOCAL_MODEL_COST_MAP=true LITELLM_MODE=PRODUCTION
  PYTHON_DOTENV_DISABLED=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 OPENHANDS_SUPPRESS_BANNER=1)
INSTALL_ENV=("${COMMON[@]}" HOME="$ROOT/install/home" TMPDIR="$ROOT/install/tmp"
  PIP_CONFIG_FILE=/dev/null PIP_DISABLE_PIP_VERSION_CHECK=1)
PROBE_ENV=("${COMMON[@]}" ISSUE46_ROOT="$ROOT/probe" HOME="$ROOT/probe/home"
  TMPDIR="$ROOT/probe/tmp" OH_PERSISTENCE_DIR="$ROOT/probe/persist"
  OPENHANDS_AGENT_SERVER_CONFIG_PATH="$ROOT/probe/absent.json")
FACTORY_ENV=("${COMMON[@]}" HOME="$ROOT/factory-check/home" TMPDIR="$ROOT/factory-check/tmp"
  OH_PERSISTENCE_DIR="$ROOT/factory-check/persist" OH_FACTORY_LIVE=0
  OPENHANDS_AGENT_SERVER_CONFIG_PATH="$ROOT/factory-check/absent.json")
"${INSTALL_ENV[@]}" "$PY" -I -m venv "$V"
"${INSTALL_ENV[@]}" "$PY" -I -m venv "$FV"
"${INSTALL_ENV[@]}" "$V/bin/python" -I -m pip install \
  "openhands-agent-server==$SDK_VERSION" "openhands-sdk==$SDK_VERSION" \
  "openhands-tools==$SDK_VERSION" "openhands-workspace==$SDK_VERSION" 'litellm==1.108.30' pytest
"${INSTALL_ENV[@]}" "$FV/bin/python" -I -m pip install -e "${CO}[test]"
"${PROBE_ENV[@]}" "$V/bin/python" -I -m pip freeze > "$ROOT/$VENV_NAME.freeze"
"${FACTORY_ENV[@]}" "$FV/bin/python" -I -m pip freeze > "$ROOT/factory.freeze"
```

### Check installed bytes without importing OpenHands

```bash
cd "$ROOT/probe/work"
"${PROBE_ENV[@]}" "$V/bin/python" -I -B - "$SDK" "$SDK_VERSION" <<'PY'
from importlib.metadata import distribution, version
from pathlib import Path
import sys
print(sys.version)
for name in ("openhands-agent-server", "openhands-sdk", "openhands-tools", "openhands-workspace"):
    assert version(name) == sys.argv[2], name
    print(name, version(name))
assert version("litellm") == "1.108.30"
for name in ("litellm", "httpx", "fastapi", "pytest"):
    print(name, version(name))
source = Path(sys.argv[1]) / "openhands-agent-server/openhands/agent_server"
dist = distribution("openhands-agent-server")
for rel in ("docker_runtime/routers.py", "docker_runtime/registry.py", "docker_runtime/proxy.py",
            "docker_runtime/provisioning.py", "conversation_service.py", "server_context.py",
            "config.py", "api.py", "persistence/store.py"):
    installed = Path(dist.locate_file("openhands/agent_server/" + rel))
    expected = source / rel
    assert installed.is_file() and expected.is_file(), rel
    assert installed.read_bytes() == expected.read_bytes(), rel
    print("identical", rel)
PY
```

### Exercise the pre-import refusals

These controls deliberately produce collection errors. The wrapper verifies
the result and absence of the imports in the same interpreter.

```bash
cd "$ROOT/probe/work"
for invalid in missing-map live-flag; do
  "${PROBE_ENV[@]}" "$V/bin/python" -I -B - "$invalid" "$PROBE" <<'PY'
import os, sys, pytest
if sys.argv[1] == "missing-map":
    del os.environ["LITELLM_LOCAL_MODEL_COST_MAP"]
else:
    os.environ["OH_FACTORY_LIVE"] = "0"
result = pytest.main(["--noconftest", "-p", "no:cacheprovider", "-q", sys.argv[2]])
assert result == 2 and not ({"openhands", "litellm"} & sys.modules.keys())
print(sys.argv[1], "refused before SDK imports")
PY
done
```

### Run the scenarios and repeats

```bash
cd "$ROOT/probe/work"
"${PROBE_ENV[@]}" "$V/bin/python" -I -B -m pytest --noconftest -p no:cacheprovider -s -v "$PROBE" | tee "$ROOT/observations.log"
for run in 1 2 3 4 5; do
  "${PROBE_ENV[@]}" "$V/bin/python" -I -B -m pytest --noconftest -p no:cacheprovider -q "$PROBE"
done
```

### Verify the pinned factory checkout

```bash
cd "$ROOT/factory-check/work"
"${FACTORY_ENV[@]}" "$FV/bin/python" -I -B - "$CO" <<'PY'
from importlib.metadata import version
from pathlib import Path
import sys
import oh_factory
assert Path(oh_factory.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve() / "src")
for name in ("openhands-agent-server", "openhands-sdk", "openhands-tools", "openhands-workspace"):
    assert version(name).startswith("1.67."), name
    print(name, version(name))
PY
"${FACTORY_ENV[@]}" "$FV/bin/python" -I -B -m pytest --noconftest -p no:cacheprovider \
  -m "not live" -rs "$PROBE" "$CO/tests/test_docs.py"
```
