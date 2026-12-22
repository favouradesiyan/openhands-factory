# oh-factory

`oh-factory` is meant to be used from an [OpenHands](https://github.com/OpenHands/software-agent-sdk)
Automation. Today its plugin (`plugins/oh-factory`) is a **dry-run-only trigger** over a
**separately installed persistent coordinator**: the `oh-factory` runner, plus an
operator-owned TOML, SQLite state and workspace. That coordinator assigns different
models to planning, implementation and independent review, and keeps their progress
and evidence across restarts. OpenHands provides the agents, Agent Server and
automation infrastructure; this project coordinates the roles.

A complete managed install is **not shipped yet**. In that future version, the plugin
would install and bootstrap the runner, dependencies, configuration and credentials
for you. There is no marketplace or one-click entry today. The factory connects
tasks, checks and independent review into a repeatable workflow and produces
reviewed **draft** changes; maintainers control merges.

| Workflow | Input → result | Guide |
| --- | --- | --- |
| Issue to draft | Ready GitHub/GitLab issue → plan → implementation → checks → independent review → draft PR/MR | [Usage](docs/usage.md), [delivery contracts](docs/delivery.md) |
| Feature/epic | Approved spec or Jira epic → dependency graph → bounded parallel changes | [Features and Jira](docs/features.md) |
| Autofix | Allowed source paths → independently reproduced defect → admitted issue → draft repair | [Discovery](docs/delivery.md#functional-defect-discovery) |

## Use with OpenHands

Register the plugin in an OpenHands Automation with these plugin-spec values:

| Field | Value |
| --- | --- |
| `source` | `https://github.com/favouradesiyan/openhands-factory.git` |
| `repo_path` | `plugins/oh-factory` |
| `ref` | `91d480f36081c7f878a0593009ed2ced9190cd71` |

The `ref` must be a reviewed, full 40-character commit SHA, and the runner below
must be installed from the same commit. Changing the pin is itself a reviewed change.
The plugin only triggers the coordinator you install; it does not install anything.

**Polling** is the supported path for a local or desktop backend. The `github-issue`
recipe needs an OpenHands GitHub event forwarder that GitHub can reach; a
localhost-only desktop cannot receive public webhooks. Enabled publication exits 3
until [#26](https://github.com/favouradesiyan/openhands-factory/issues/26) and the
pinned container/private-checkout pilot pass. See [Automation](docs/automation.md)
for registration, preflight and smoke evidence.

## Requirements and install

Use a dedicated trusted Mac or Linux account with Python 3.12+, Git and the tools
needed to test your target repository. SDK-default ACP adapters also need Node.js
and `npx`. GitHub job-log reads need `gh`; Git handles publication pushes and the
pinned in-process HTTP transport handles JSON reads and writes. Docker and a compatible Agent Server
image are additional requirements for Autofix discovery.

Install the runner from a pinned, reviewed commit. Operators do not need to clone
this repository.

```sh
# Operator-owned absolute paths outside every agent checkout; adjust as needed.
RUNNER_VENV="$HOME/.local/share/oh-factory/venv"
CONFIG="$HOME/.config/oh-factory/factory.toml"
PLUGIN_SOURCE=https://github.com/favouradesiyan/openhands-factory.git
PLUGIN_SHA=91d480f36081c7f878a0593009ed2ced9190cd71   # reviewed pin

python3.12 -m venv "$RUNNER_VENV"
"$RUNNER_VENV/bin/python" -m pip install "oh-factory @ git+${PLUGIN_SOURCE}@${PLUGIN_SHA}"
"$RUNNER_VENV/bin/python" -c 'from importlib.metadata import distribution; import json,sys; assert json.loads(distribution("oh-factory").read_text("direct_url.json"))["vcs_info"]["commit_id"] == sys.argv[1]' "$PLUGIN_SHA"
```

The last command proves the installed revision. Re-running the block with the same
SHA is safe for a stopped runner. For an existing service, follow the
[backup and cutover procedure](docs/usage.md#upgrade-an-existing-runner) first.
Fetch the example configuration from the same commit the first time
only; an existing `$CONFIG` is never replaced:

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
# Edit "$CONFIG": sandbox repo, models, credential-variable names,
# absolute state_db/workspace paths and the repo's real check commands.
"$RUNNER_VENV/bin/oh-factory" validate -c "$CONFIG"
```

To compare against a newer pinned example, download it to a separate file and merge
by hand; never replace a configured `$CONFIG` while the runner is active (pause
intake and drain first). Both downloads require the remote to be readable from the
runner; private mirrors and authenticated fetches fall under
[#26](https://github.com/favouradesiyan/openhands-factory/issues/26) and the
private-checkout pilot. Source checkouts are for contributors; see
[contributing](docs/contributing.md).

Keep the runner installation separate from agent workspaces. Follow
[upstream SDK installation](https://docs.openhands.dev/sdk) for SDK/platform requirements; see [security](docs/security.md) before granting access.

## Five-minute configuration check

In a new shell, first re-set `RUNNER_VENV` and `CONFIG` to the same values as above.

```sh
"$RUNNER_VENV/bin/oh-factory" validate -c "$CONFIG"
"$RUNNER_VENV/bin/oh-factory" doctor -c "$CONFIG" --project sandbox
```

`validate` needs no credentials. `doctor` checks local credential presence and
saved cooldowns; it does not contact the model or validate publisher permissions.
For `doctor` to pass, sign in to the configured native CLI or provide the named
API-key variables in the runner environment. Never paste secrets into TOML.

With a disposable sandbox issue labelled `factory:ready`, valid tracker access
and two independent model identities configured:

```sh
"$RUNNER_VENV/bin/oh-factory" tick -c "$CONFIG" --project sandbox
"$RUNNER_VENV/bin/oh-factory" status -c "$CONFIG" --job-id sandbox:issue-3
"$RUNNER_VENV/bin/oh-factory" serve -c "$CONFIG"
```

Replace `3` with the issue number reported by `tick`. The dashboard is at
<http://127.0.0.1:8080>. Default **dry-run prevents branch/draft publication**;
it still reads the tracker, invokes real models, writes a local checkout and runs
its tests. Model execution can take longer than five minutes. The [step-by-step
guide](docs/usage.md) covers credentials, expected output and supervised publication.

## Develop the factory itself

Use [examples/self-development.toml](examples/self-development.toml) with the
[supervised self-development guide](docs/self-development.md). It routes tracked
issues through plan approval, implementation, checks and independent diff review,
with Claude → Astra 6.3 → Sol 6.2 configured for each role. The older
`examples/factory.toml` is only a manual executor smoke; its review text does not
gate later stages. Both require compatible, authenticated model clients.

## Current operating limits

New deliveries retain rejection feedback and repair automatically, with three
normal rounds plus two buffer rounds shared across initial stages. This does not
reset old attempts or approve previously rejected work. Provider availability
fallback is separate from this repair budget. Claude can be primary with Codex
backups; [model selection](docs/model-matrix.md) explains identity and independence.

An uncertain stopped writer requires reconciliation before replacement. The
[writer handoff work (#26)](https://github.com/favouradesiyan/openhands-factory/issues/26)
and live deployment acceptance still gate unattended publication. The Automation
wrapper currently accepts dry-run only. GitLab path-reassignment acceptance also
requires a disposable live project. Passing local tests is not that acceptance.

## Documentation

Start at the [documentation index](docs/README.md). Main references:

- [Usage and new-repository checklist](docs/usage.md)
- [Configuration reference](docs/configuration.md)
- [Architecture](docs/architecture.md) and [security](docs/security.md)
- [Troubleshooting and blocked runs](docs/troubleshooting.md)
- [Models and fallback](docs/model-matrix.md)
- [Dashboard](docs/dashboard.md), [Automation](docs/automation.md), [station interoperability](docs/interop.md)
- [Live smoke procedure](docs/smoke-procedure.md) and [contributing](docs/contributing.md)

Automated tests use local repositories, fixture ACP servers and fake SCM/provider
responses. Native-provider checks are opt-in and recorded separately. No release
is created by following this guide.

The GitHub JSON transport change has credential-free verification only; live GitHub
acceptance is a later maintainer step.
