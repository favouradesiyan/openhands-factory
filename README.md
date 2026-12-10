# oh-factory

Role-based runner that dispatches each stage of a job to a fresh
[OpenHands Software Agent SDK](https://github.com/OpenHands/software-agent-sdk)
conversation. A role is served by one of:

| Profile kind | SDK class | Use |
| --- | --- | --- |
| `api` | `Agent` | Any LiteLLM-style endpoint, including internal OpenAI-compatible ones |
| `acp` (`provider = "codex"`) | `ACPAgent` | Codex via its native ChatGPT sign-in on a trusted host |
| `acp` (`provider = "claude-code"`) | `ACPAgent` | Claude Code with an organization-approved API key |

Launch commands default to the pinned presets in SDK `ACP_PROVIDERS` and can be
overridden with a trusted `command = [...]` argv list. Each project assigns its
own roles; `review = { profile = "claude", model = "..." }` selects a model per role.
Stage, profile, conversation and evidence IDs, status and errors are stored in SQLite,
and rerunning a job skips completed stages.

```bash
python -m pip install '.[test]'
python -m pytest                       # credential-free: fixture ACP server + stubbed API side
oh-factory validate -c examples/mixed.toml
oh-factory doctor   -c examples/mixed.toml     # reports missing sign-ins, with the fix
oh-factory smoke    -c examples/mixed.toml --project demo --job-id smoke-1 --task "..."
oh-factory status   -c examples/mixed.toml --job-id smoke-1
```

Authentication stays out of repository config, prompts and GitHub Actions: config holds
only environment-variable *names*. See [docs/smoke-procedure.md](docs/smoke-procedure.md)
for the live checks that need your login.

## Local dashboard

```bash
oh-factory serve -c examples/mixed.toml  # http://127.0.0.1:8080
```

View runs, stage models and usage, attempt history, output/evidence, live SDK log
tails, and profile readiness. The read-only page refreshes automatically and
tracks elapsed time, last activity and stale runs. macOS notifications announce
blocked, stale and finished runs. Use `--stale-after SECONDS` to change the
15-minute threshold or `--no-notifications` to disable alerts. It reads the same
state database as CLI and scheduled runs; start a run first or pass `--state-db`.
See [dashboard safety, JSON API and Canvas reuse](docs/dashboard.md).

## GitHub issue to draft

See [OpenHands station interoperability](docs/interop.md) for triage, review and
watchdog integration, current handoff limits and revision ownership.

Start with [examples/github.toml](examples/github.toml). Set the allowlisted `repo`,
explicit model IDs and check commands for your sandbox. Install `git` and `gh` and
export the configured publisher token and agent API keys on the trusted runner.
The publisher needs issue/PR read access, contents write, and pull-request write.
`workspace` is the parent of isolated task checkouts, not a checkout to modify.
Keep both the SQLite database and workspaces on persistent disk.

```bash
oh-factory validate -c examples/github.toml
oh-factory tick -c examples/github.toml --project sandbox
oh-factory submit -c examples/github.toml --project sandbox --issue 3
oh-factory status -c examples/github.toml --job-id sandbox:issue-3
```

`tick` selects one open issue carrying the exact configured `ready_label` (default
`factory:ready`). `submit` explicitly selects an issue and enforces the same label
requirement. Unlabeled issues never enter a checkout. Both commands acquire an
owned SQLite lease and renew it during agent turns, checks, and provider calls.
A checkout lock also prevents an expired worker and its replacement from editing
the same files. Losing ownership stops the worker before it can publish. Blocked
issues remain for operator attention while `tick` can select other admitted issues;
`submit` can retry a transient check or authentication failure.

Delivery projects default to `planner`, `plan_reviewer`, `implementer`, and
`diff_reviewer` stages. The spec, conversation IDs, model IDs, check output, and
review evidence are persisted. Each reviewer must use a known, different model
from its author; different profile names alone do not count. This comparison uses
completed assignments from the database when resuming. Reviews must end with
exactly `VERDICT: APPROVE` or `VERDICT: REJECT` on the final nonblank line. Missing,
malformed, or multiple verdicts reject. Rejections block this slice for operator
review; it does not automatically repair rejected implementations.

The implementer commits its changes. Required checks run with a timeout, and both
check evidence and diff approval bind to immutable input SHAs persisted before
execution. A clean tree and an unchanged reviewed HEAD are required at publication
and on resume. Changing the checked commit or check commands blocks reuse of
cached evidence. Retain the database and checkout together; do not edit a completed
implementation and expect its approval to carry over.

Publication defaults to `dry-run`: no remote branch or draft is written. After
inspecting the evidence, set `publication = "enabled"` and run `tick` or `submit`
again. Reserve the configured bot prefix (`factory/` by default); the stable branch
is `factory/issue-N`. The publisher first finds any existing PR and remote head.
It adopts only an open draft matching the repository, source issue, base and head
branch, refuses unexpected remote commits, and uses an explicit remote SHA lease
when pushing. Credentials are used only from a temporary trusted Git repository,
not the agent-controlled Git config. The draft links the issue and includes the
spec, exact reviewed SHA and evidence. A restart after pushing or creating the
draft reconciles against that same branch and issue marker before updating it.
Maintainers control readiness and merging; a PR marked ready for review blocks
further publication.

Publisher-token variables from **all configured projects**, standard GitHub token
variables, and aliases containing those token values are removed from agent and
check environments. The SDK's ambient environment is scrubbed for each complete
conversation lifetime, and API terminals use a fresh subprocess rather than a
shared tmux environment. Publisher variables cannot double as agent API-key
variables. This is environment isolation on a trusted host, not an OS sandbox;
use a dedicated account and scoped credentials. Provider authentication remains
available to the configured agents. No live publication is part of the automated
suite: tests use fake SCM, local Git repositories and the fixture ACP subprocess.

## Status against issue #2

See the pull request description for which acceptance criteria are verified by automated
tests and which depend on the live smoke procedure.
