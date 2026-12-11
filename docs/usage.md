# Operator guide

[Documentation index](README.md) · [Configuration](configuration.md) · [Troubleshooting](troubleshooting.md)

## 1. Install on a clean Mac

Install Python 3.12 or later, Git and, for GitHub delivery, GitHub CLI (`gh`). Install
Node.js/`npx` for the SDK's default ACP commands. Use the official installers or
your organization's package manager; do not install tools inside the application
bundle of Agent Canvas. Follow [OpenHands SDK setup](https://docs.openhands.dev/sdk)
for its supported runtime requirements.

```sh
git clone https://github.com/favouradesiyan/openhands-factory.git
cd openhands-factory
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest tests/test_config.py tests/test_docs.py
```

The tests above are credential-free. They verify the documented configuration
contracts, not your provider account or target repository. A new machine still
needs the sign-in and sandbox checks below; this guide is not evidence that a
clean-Mac acceptance run has been performed.

## 2. Configure one sandbox

Copy `examples/github.toml` (or `examples/gitlab.toml`) to an operator-owned location
outside all agent checkouts. Edit it with a text editor. Replace every placeholder.

- Set the actual repository and base branch. Use a disposable public sandbox for
  the first dry-run. GitLab accepts a quoted numeric project ID or namespace path.
- Use absolute paths for `state_db` and `workspace`. Create their parent directories
  and keep them on persistent local disk. `workspace` is a parent for isolated
  delivery checkouts, not your working repository.
- Set exact provider-supported models for the author and reviewer. They must have
  distinct verified identities. Profile names alone do not make them independent.
- Set `checks` to commands that actually run in the target checkout, including its
  dependency installation strategy. The target repository must provide those tools.
- Keep `publication = "dry-run"`, `initial_max_repairs = 5` and a dedicated branch
  prefix. Config and state are trusted operator inputs; agents must not edit them.

For example, store personal config/state under `~/.config/oh-factory/personal/`
and `~/.local/state/oh-factory/personal/`. TOML does not expand `$VARIABLE` in paths. Workspace handling expands `~`, but
state-path handling differs between commands; write real absolute paths for both. Relative paths use the process's
working directory, not the config file's directory.

## 3. Supply credentials and check readiness

Config stores **variable names**, never secrets. Load the publisher token and
model API keys through your approved credential manager into the runner process.
For native ACP authentication, sign in with `codex login` or `claude` as the same
OS user that will execute the runner. The configured provider must permit that
usage. Follow its current terms and your organization's policy; native sign-in
is not a substitute for approved service credentials.

GitHub publication needs Contents and Pull requests write, Issues read and the
native Actions/Checks reads used by feedback. Workflow changes may need additional
workflow permission. A read-only tracker token can be used for a public-repository
dry-run. Private checkout authentication is a separate deployment acceptance step.
For GitLab, read [the project-token requirements](delivery.md#gitlab-issue-to-draft-mr):
enabled Git pushes require a verified project access token, not a broad PAT.

```sh
oh-factory validate -c /absolute/path/factory.toml
oh-factory doctor -c /absolute/path/factory.toml --project sandbox
```

Expected: `validate` prints `OK`; `doctor` prints each role's ordered chain and
`ready` for at least one profile in each chain. It returns nonzero when a role has
no locally usable candidate. A missing secondary profile may be printed as
`BLOCKED` while the command succeeds because another candidate is ready.

`doctor` reads local credentials and saved cooldowns and creates/opens the state
DB. It does not ping providers, confirm model access, test tracker scope, or prove
review independence. A real turn performs protocol identity checks. A model shown
in an app menu may be unavailable to an older ACP adapter/client; see [models](model-matrix.md).

## 4. Run one admitted issue without publication

Create a small issue in your sandbox with a clear outcome, bounded changes and
acceptance checks. Apply the exact configured label (`factory:ready` by default).
Do not label a whole backlog before completing the pilot.

```sh
oh-factory tick -c /absolute/path/factory.toml --project sandbox
```

`tick` selects one eligible issue. To select a particular admitted issue:

```sh
oh-factory submit -c /absolute/path/factory.toml --project sandbox --issue 3
oh-factory status -c /absolute/path/factory.toml --job-id sandbox:issue-3
```

Replace `3` with your issue number. Unlabelled issues are refused. The stages are
planner → plan reviewer → implementer → local checks → diff reviewer. Expect
`dry-run` delivery status with passed checks and a reviewed SHA; no remote branch
or draft is created. Dry-run still consumes model usage, reads tracker data and
runs code locally. Use [security guidance](security.md) before running untrusted code.

## 5. Inspect evidence and publish a draft under supervision

```sh
oh-factory serve -c /absolute/path/factory.toml --port 8080
```

Open <http://127.0.0.1:8080>. Select a run for stages, requested/effective models,
attempts, review output and logs. The dashboard is read-only. A log fetch failure
is not itself proof that the underlying stage failed. Follow [dashboard diagnostics](dashboard.md).

Inspect the source issue, local diff, checks and exact-head independent review.
Complete the relevant [live sandbox smoke procedure](smoke-procedure.md). For a
supervised publication only, set that project's `publication` to `enabled`, then
repeat the same `submit`. It rechecks admission, source requirements, ownership,
checks and review before pushing the same reserved branch and creating/updating
one owned draft. Unexpected remote changes block rather than being overwritten.

A maintainer decides when a draft is ready and when to merge. The factory does not
approve its own PR. The Automation wrapper still rejects unattended publication;
[#26](https://github.com/favouradesiyan/openhands-factory/issues/26) and deployment
acceptance must complete before removing that gate.

## 6. Resume, repair and understand status

- `running`: an active worker may own a lease; inspect its last activity before acting.
- `dry-run`: local delivery passed; no remote draft was published.
- `published`: a draft was published; this does not mean merged or that later CI passed.
- `blocked`: an explicit gate failed. Read the error and the last review/check evidence.
- `pending`/`waiting`: work has not advanced or is waiting for admission/dependencies/capacity.

New deliveries automatically repair rejected plans, failed checks and rejected
code. The initial execution plus **five shared repair reservations** gives three
normal repair rounds and two buffer rounds. Invalid review formatting retries the
reviewer only. Authors and reviewers receive chronological feedback. Model outages
have a separate retry/fallback policy and do not replenish repair budgets.

After resolving a recoverable external condition, retry **the same** `submit` and
job ID with the original state/workspace. Completed evidence is reused only when
its inputs still match. Ordinary `tick` skips most blocked deliveries. It rechecks ordinary GitHub
`DependencyPending` and `DependencyUnavailable` cases on later polls; it is not an
unlimited restart loop. Old deliveries are not automatically enrolled in the new
repair policy. Increasing config limits, changing models, deleting the DB or
inventing a new job ID is not a valid way to bypass a failed review.

A timed-out agent/check may still write. For `WorkspaceDrainRequired`, stop intake,
identify and drain the old writer, preserve the checkout/evidence and follow the
[recovery guidance](troubleshooting.md). Current code does not prove that an
abandoned process has stopped. Historical failures remain history even when a
replacement PR has merged. Use the [archive annotation](troubleshooting.md#dashboard-and-historical-runs)
to hide resolved historical cards while keeping their original evidence; do not
relabel rejected work as a successful review.

## 7. Add a repository or company setup

Before admitting its first issue, confirm:

- An owner approves the repository, model providers, data residency and credentials.
- A dedicated runner account/config/DB/workspace separates it from personal work.
- The repo, base, ready label, reserved branch prefix and token scope are correct.
- Checks work in a fresh checkout with a timeout and no publisher credentials.
- Independent reviewer identities and enough fallback capacity are available.
- The sandbox dry-run and supervised draft/restart acceptance have passed.
- Branch protection and a human merge policy are in place.
- Logs/state retention and incident recovery have an owner.

Reuse profile definitions only within the same trust boundary. Separate personal
and work configs, state databases, provider homes/logins, key variables, model
policies and workspaces. A named profile is not a security boundary; a separate
OS account or managed runtime is stronger. Do not point two independent configs
at the same workspace with unrelated state databases.

For dependent work, use [feature import](features.md) rather than launching all
children blindly. Independent admitted issues can run in parallel under global,
project and feature `max_active` limits. Approval and dependency gates still apply.

## 8. Schedule dry-run work

Prefer [OpenHands Automation recipes](automation.md), which pin the installed
revision and share the same state. For a simple trusted-host cron job, use absolute
paths and a dedicated wrapper that loads credentials securely and executes one tick:

```sh
#!/bin/sh
set -eu
cd /absolute/operator/directory
# Load approved credentials here from your credential manager; never echo them.
exec /absolute/runner/.venv/bin/oh-factory tick \
  -c /absolute/operator/dry-run.toml --project sandbox
```

Use that wrapper from cron, for example `*/15 * * * * /absolute/operator/tick.sh`.
Keep the wrapper/config operator-owned and the scheduled config in dry-run.
For macOS launchd, put the absolute wrapper path in `ProgramArguments`, set
`WorkingDirectory` and `StartInterval`, and use dedicated stdout/stderr log paths.
Do not copy interactive shell assumptions into launchd: it has a different PATH
and no automatic shell-profile environment. Consult [Apple's launchd guide](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)
for the OS service definition.

A sleeping Mac cannot execute agents. Scheduled work may be delayed until wake;
cron misses sleep-time ticks. After wake/restart, inspect status before retrying:
a missed schedule does not authorize stealing a live workspace or resetting a
lease. For reliable service use an always-on managed runner after the handoff gate
and live pilot pass. Keep scheduling and retry policy separate.
