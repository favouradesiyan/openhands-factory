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

## Known limitation

The SDK launches each ACP subprocess with the coordinator's full environment, and the API
agent's terminal inherits it. Every agent can therefore read any provider key exported to the
coordinator. Run the coordinator with only the keys its profiles need, in a dedicated trusted
account, until per-profile environment scrubbing is added.

## Status against issue #2

See the pull request description for which acceptance criteria are verified by automated
tests and which depend on the live smoke procedure.
