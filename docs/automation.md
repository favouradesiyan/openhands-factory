# OpenHands Automation packaging

The factory plugin supports **dry-run polling and GitHub issue-label intake**. Both recipes call the
installed `oh-factory` CLI against the same TOML, SQLite database and workspace as the operator's CLI.
OpenHands owns scheduling, event receipt, execution and run history. The factory owns issue claims,
role state and draft reconciliation. The plugin is a trigger over a separately installed coordinator,
not a managed installer: it does not install the runner, dependencies, configuration or credentials,
and there is no marketplace entry.

Unattended publication exits 3 before CLI dispatch. Issue #26 must establish verified runtime
teardown and drain, and the pinned container/private-checkout pilot must pass before the gate can
be lifted. Keep the dry-run service on a dedicated sandbox host under one trusted operator. Issue 8
remains open. [Scoped plan and deferred checklist](automation-plan.md#deferred-checklist-issue-26-and-pilot)

For the factory's own tracked issues, use the
[canonical self-development TOML](../examples/self-development.toml) and
[supervised guide](self-development.md). It uses the same SCM Delivery gates as
the generic GitHub example. The manual `examples/factory.toml` smoke does not.
The install pin below includes this template, Claude 5.6 profile settings and the audited
recovery commands. Use the same commit for the runner, plugin and downloaded
configuration. This does not lift the wrapper's publication gate or replace the
pending desktop/private-checkout pilot.

## Install the CLI on macOS or Linux

Install Python 3.12+, Git, and the check tools required by the sandbox repo. Add Node.js (`npx`) for
SDK-default ACP commands, or install your chosen native CLI and adapter for a trusted custom argv.
Record the OS, architecture and versions. Use an absolute `RUNNER_VENV` path and a fetchable, reviewed
40-character commit SHA that contains the plugin manifest and script. The recipe templates carry an
invalid placeholder until the reviewed commit is available. No clone is needed; reinstalling the same
SHA is safe for a stopped runner. For upgrades, follow the
[backup and cutover procedure](usage.md#upgrade-an-existing-runner) before changing
an existing installation.

```sh
# Operator-owned absolute paths outside every agent checkout; adjust as needed.
RUNNER_VENV="$HOME/.local/share/oh-factory/venv"
CONFIG="$HOME/.config/oh-factory/factory.toml"
PLUGIN_SOURCE=https://github.com/favouradesiyan/openhands-factory.git
PLUGIN_SHA=f594380afa54520b85d72b39667892d9fc7651db   # reviewed pin

python3.12 -m venv "$RUNNER_VENV"
"$RUNNER_VENV/bin/python" -m pip install "oh-factory @ git+${PLUGIN_SOURCE}@${PLUGIN_SHA}"
"$RUNNER_VENV/bin/python" -c 'from importlib.metadata import distribution; import json,sys; assert json.loads(distribution("oh-factory").read_text("direct_url.json"))["vcs_info"]["commit_id"] == sys.argv[1]' "$PLUGIN_SHA"
```

Set `CONFIG` to this runner's dedicated dry-run TOML. If it does not exist yet, create it from
[the GitHub TOML example](../examples/github.toml) at the same commit. If it exists, reuse it unchanged:

```sh
if [ -e "$CONFIG" ]; then
  echo "Keeping existing $CONFIG"
else
  mkdir -p "$(dirname "$CONFIG")"
  curl -fsSL -o "$CONFIG.download" \
    "https://raw.githubusercontent.com/favouradesiyan/openhands-factory/${PLUGIN_SHA}/examples/github.toml" \
    && mv "$CONFIG.download" "$CONFIG"
  chmod go-w "$CONFIG"
fi
```

Both downloads require the remote to be readable from the runner; private mirrors and authenticated
fetches are part of #26 and the private-checkout pilot. To compare against a newer pinned example,
download it to a separate file and merge by hand. Set the sandbox
repo, exact ready label, roles and checks. Use absolute `state_db` and `workspace` paths on persistent
local disk and create the database parent directory. The CLI and Agent Server must see the same
files under the same paths, including the CLI's virtual environment. Keep the CLI and TOML outside
the role checkout and give only the operator write access to the files and their parent directories.
Use a dedicated TOML for automation with `publication = "dry-run"`. Pause intake and drain the
dedicated runner before editing or replacing its configuration.

Supply the TOML project's `token_env` through the trusted runner environment using a sandbox token
with read access only. Dry-run still reads GitHub issues and prepares a local checkout. Use a public
sandbox for this phase. Supply any required role credentials separately and add their variable
names to `pass_env`. Keep credential values out of recipes, TOML, prompts and logs. The wrapper
filters Automation and Agent Server credentials from the CLI environment. A scoped secret handoff
and private checkout setup remain part of #26.

Set `PROJECT` to the TOML project name; the supplied example uses `sandbox`.

```sh
PROJECT=sandbox   # the [projects.<name>] key in CONFIG
chmod go-w "$CONFIG" "$RUNNER_VENV/bin/oh-factory"
"$RUNNER_VENV/bin/oh-factory" validate -c "$CONFIG"
"$RUNNER_VENV/bin/oh-factory" doctor -c "$CONFIG" --project "$PROJECT"
```

## Register the pinned dry-run recipes

Use the installed Agent Canvas runtime services to locate the Automation endpoint and the Agent
Server endpoint. The recipe contract uses Automation commit `ac58fe0bfac2f1b5add06dbd33e08e0445498981`
and Agent Server/SDK 1.67.0. Authenticate to each service with its own session key. Preflight the Python version
(`python3` 3.11+ for the wrapper), executable, TOML, DB parent and workspace paths from the actual
Agent Server execution environment. The Desktop shell and Agent Server can have different paths
and environment variables. Use the polling recipe when the desktop stack has no reachable event
source. [Agent Canvas service discovery](https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/agent-canvas-environment/SKILL.md)
· [OpenHands API](https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/openhands-api/SKILL.md)

In a new shell, first re-set `RUNNER_VENV`, `CONFIG`, `PLUGIN_SOURCE`, `PLUGIN_SHA` and `PROJECT` to
the same values as the install. Fetch the recipe template from the same commit into a fresh scratch directory,
then use `jq` to render one recipe at a time. Set `STATE_DB`, `WORKSPACE`, `REPO` and `READY_LABEL`
to the exact values in `CONFIG`, and set `MODE` to `poll` or `github-issue`. Set `PASS_ENV_JSON` to a JSON
array of names, for example `["REVIEWER_API_KEY"]`.

```sh
RECIPE_DIR="$(mktemp -d)"
curl -fsSL -o "$RECIPE_DIR/$MODE.json.in" \
  "https://raw.githubusercontent.com/favouradesiyan/openhands-factory/${PLUGIN_SHA}/examples/automation/$MODE.json.in"
jq -e --arg sha "$PLUGIN_SHA" --arg source "$PLUGIN_SOURCE" \
  --arg cli "$RUNNER_VENV/bin/oh-factory" --arg config "$CONFIG" \
  --arg project "$PROJECT" --arg db "$STATE_DB" --arg workspace "$WORKSPACE" \
  --arg repo "$REPO" --arg label "$READY_LABEL" --argjson pass_env "$PASS_ENV_JSON" '
  def literal: "`" + (tojson | gsub("`"; "\\`")) + "`";
  if ($sha | length == 40 and test("^[0-9a-f]+$")) and .plugin.source == $source
  then .plugin.ref = $sha
       | .config += {cli_path: $cli, config_path: $config, project: $project,
                    state_db: $db, workspace: $workspace, repo: $repo,
                    ready_label: $label, pass_env: $pass_env}
       | if .config.mode == "github-issue" then
           .trigger.filter = ("repository.full_name == " + ($repo | literal)
             + " && contains(issue.labels[].name || `[]`, " + ($label | literal) + ")")
         else . end
  else error("expected a reviewed lowercase 40-hex SHA and the recipe Git URL") end
' "$RECIPE_DIR/$MODE.json.in" > "$MODE.json"
```

Use **Git URLs**. A plain filesystem path makes the SDK load working-tree bytes, bypassing ref
resolution. For offline rehearsal a `file:///absolute/repo` Git URL with a full SHA works with the
SDK fetcher. If you have a checkout, you can optionally check that the selected commit contains both
plugin files using
`git cat-file -e "$PLUGIN_SHA:plugins/oh-factory/.plugin/plugin.json"` and
`git cat-file -e "$PLUGIN_SHA:plugins/oh-factory/scripts/run.py"`.

The following requests are for the operator's dedicated desktop sandbox. Set `AUTOMATION_API` to
the discovered Automation base ending in `/api/automation/v1`. Supply `AUTOMATION_KEY` securely
from that service's session auth. The Agent Server key is separate.

```sh
curl -fsS -H "X-Session-API-Key: $AUTOMATION_KEY" "$AUTOMATION_API/capabilities"
curl -fsS -H "X-Session-API-Key: $AUTOMATION_KEY" --get "$AUTOMATION_API/plugin-spec/preflight" \
  --data-urlencode "source=$PLUGIN_SOURCE" --data-urlencode "ref=$PLUGIN_SHA" \
  --data-urlencode "repo_path=plugins/oh-factory" |
  jq -e --arg sha "$PLUGIN_SHA" '.resolved_ref == $sha'
```

Proceed only after preflight returns true and capabilities report readiness and a maximum timeout
of at least 1,800 seconds. For `github-issue`, require the `github` source and `issues.labeled`
event. Configure the sandbox's OpenHands GitHub event forwarder and the Automation service's
shared `AUTOMATION_WEBHOOK_SECRET` through the deployment's secret settings. GitHub must be able to
reach the forwarder, which sends signed normalized events to
`/api/automation/v1/events/{org_id}/github`. A localhost-only desktop cannot receive GitHub webhooks;
use the `poll` recipe there.
[Automation registration and triggers](https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/openhands-automation/SKILL.md)
· [Pinned event router](https://github.com/OpenHands/automation/blob/ac58fe0bfac2f1b5add06dbd33e08e0445498981/openhands/automation/event_router.py)

```sh
curl -fsS -H "X-Session-API-Key: $AUTOMATION_KEY" -H 'Content-Type: application/json' \
  --data-binary "@$MODE.json" "$AUTOMATION_API/plugin-spec"
curl -fsS -H "X-Session-API-Key: $AUTOMATION_KEY" "$AUTOMATION_API/$AUTOMATION_ID"
```

Set `AUTOMATION_ID` from the registration response. Read back the stored pin, config and timeout
(1,800 seconds), and keep the registration private. The ACP `prompt_timeout` measures inactivity.
In the pilot, measure full wall-clock time against the Automation deadline and record the role
and check timings.

## Operator smoke and evidence

1. Pause competing intake before registering a recipe for the smoke test. Use a fresh sandbox
   issue A. For polling, manually dispatch the
   installed poll recipe with `POST /{id}/dispatch`. For event intake, deliver the labeled event
   through the configured source to the installed recipe. Require its first run to report
   `COMPLETED` with `dry-run` and
   `"$RUNNER_VENV/bin/oh-factory" status -c "$CONFIG" --job-id "$PROJECT:issue-N"` to
   show the reviewed SHA and four completed roles.
2. For the installed event recipe, redeliver with the same delivery ID and verify Automation
   deduplicates it. Replay the same payload with a fresh delivery ID and check the job ID, reviewed
   SHA and stage attempts stay the same. The raw draft-test endpoint
   (`POST /api/automation/v1/drafts/{draft_id}/dispatch` with `{"event_payload": {...}}`) is a
   diagnostic for a configured event source. Installed manual dispatch supplies no event payload.
3. Use a separate issue B to check CLI and polling overlap in the isolated sandbox. If an event
   submit cannot claim the issue, expect FAILED and a nonzero exit even if the callback is lost.
   Inspect factory status and the Automation run history. After the active worker is done, or the
   lease expires and teardown is positively known, let polling reclaim the issue or replay with a
   new delivery ID. After a command timeout, pause the recipe until teardown is verified.
4. In the dedicated sandbox, register a separate test config with enabled publication and verify
   the wrapper gate reports issue #26 and exit 3. The factory DB should show no new job or attempt
   from that run. Keep the active dry-run TOML stable throughout the test.
5. Record the runtime versions, reviewed pin, issue and run IDs, outcome, total time, reviewed SHA,
   stage attempt counts and whether the webhook was observed. After #26 and the pinned
   container/private-checkout pilot, repeat the ordered event and overlap checks with publication
   under the trusted coordinator. Require issue A's first event to create the draft and replays
   to retain its number and SHA. Then dogfood one small repo issue and record the result.

Credential-free tests exercise the wrapper, timeout probes, SDK Git pin and factory replay with
fixtures. Historical factory PRs 13, 17, 18, 19 and 20 and independently reviewed draft PR24 are
earlier self-use evidence. Fresh Mac/Linux VM installs, authenticated desktop registration and
browser verification, a real webhook, verified container teardown, the live sandbox pilot and the
subsequent repo dogfood remain pending.
