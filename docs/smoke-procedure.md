# Live smoke procedure (trusted host, operator login required)

Hosted CI never holds provider credentials, so these checks are manual. Run them on a Mac or
Linux host you trust, as the user that will run the coordinator. Record which of them you ran
in the PR or issue; unrun checks are unverified.

Prerequisites: Python 3.12+, Node.js (`npx`) for the SDK's default ACP commands, and
`python -m pip install '.[test]'`.

## 1. Codex via ChatGPT sign-in (native credential store)

1. Sign in with the Codex
   CLI: `codex login` and choose ChatGPT. This writes `$CODEX_HOME/auth.json`
   (default `~/.codex/auth.json`).
2. `oh-factory doctor -c examples/mixed.toml` should print `ready    codex`.
3. Negative check: `CODEX_HOME=$(mktemp -d) oh-factory doctor -c examples/mixed.toml` must print
   `BLOCKED  codex: ... run codex login ...`. Repeat after `codex logout` for expiry.

## 2. Claude Code with approved authentication

Anthropic directs products and services to API-key authentication, so use this for unattended
runs: `export ANTHROPIC_API_KEY=<organization-approved key>` (and `ANTHROPIC_BASE_URL` via the
profile's `base_url` for a gateway). Do not put the key in config. Interactive operators may
instead use `auth = "native"` with `CLAUDE_CODE_OAUTH_TOKEN` only where the organization allows it.

## 3. API-backed OpenHands profile

Set the `api_key_env` variable named in the profile (for example `INTERNAL_LLM_API_KEY`) and the
`base_url`/`model` of the OpenAI-compatible endpoint.

## 4. Mixed handoff

```bash
oh-factory validate -c examples/mixed.toml
oh-factory smoke -c examples/mixed.toml --project demo --job-id smoke-1 \
  --task "Add a docstring to the main module"
oh-factory status -c examples/mixed.toml --job-id smoke-1
```

Expected: `implement` (Codex ACP) completes, then `verify` (API profile) receives its output.
Each stage shows its own conversation ID.

To exercise Claude Code, swap the roles in the config and use a **new job ID** (for example
`smoke-2`); rerunning `smoke-1` would skip its completed stages without starting Claude.
Use `smoke-1` only for the resume check: interrupt with Ctrl-C mid-stage, rerun the same command,
and confirm completed stages are not repeated and the interrupted stage shows `attempts=2`.

## 5. Optional pytest wrapper

```bash
OH_FACTORY_LIVE=1 OH_FACTORY_LIVE_CONFIG=$PWD/examples/mixed.toml python -m pytest -m live -rs
```
