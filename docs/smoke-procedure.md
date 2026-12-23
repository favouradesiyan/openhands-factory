# Live smoke procedure (trusted host, operator login required)

[Documentation index](README.md) · [Operator guide](usage.md) · [Security](security.md)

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

Populate `./manual-work` with an isolated test project or configure an existing
dedicated directory. Keep the state file and configuration outside it.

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
Use `smoke-1` only for the supervised resume check. After interruption, first confirm
the old agent and its child commands have stopped and preserve the workspace.
Complete [manual recovery](usage.md#recover-a-manual-smoke-job). Rerun
the same command and check that completed stages are not repeated and interrupted
attempt history is retained. Do not infer process termination from Ctrl-C alone;
initial SCM deliveries may require explicit drain reconciliation under #26.

## 5. Optional pytest wrapper

```bash
OH_FACTORY_LIVE=1 OH_FACTORY_LIVE_CONFIG=$PWD/examples/mixed.toml python -m pytest -m live -rs
```

## 6. GitLab sandbox with internal model roles

This is a manual acceptance procedure; automated tests never call GitLab or a
model endpoint. Use an approved sandbox and a persistent trusted runner.

1. Copy `examples/gitlab.toml`, set the API root, project path or quoted numeric ID,
   two distinct approved internal model IDs, endpoint, check commands and workspace.
   Export a project access token in `token_env` (`api` + `write_repository`,
   Maintainer access on that project) and the
   separate internal model API key. Keep token values out of TOML and logs.
   Verify the project advertises an HTTPS clone URL on the API instance origin.
2. Create a small issue and apply the exact `ready_label`. Run `validate`, then
   `submit --project sandbox --issue IID` with the copied config. In default
   `dry-run`, inspect `status`: all four roles complete, checks pass, reviewed SHA
   and evidence persist, and no branch/MR is written.
3. Before production deployment, verify the token self endpoint and the exact
   numeric project's token-detail endpoint return the same active token/user IDs,
   required scopes and role. Never print the secret or full auth headers. With
   `publication = "enabled"`, submit a sandbox issue and confirm one draft MR at
   the exact reviewed SHA. Repeat with broad PAT/group, another-project, expired,
   revoked and Developer credentials: none may reach a Git push. Denied metadata
   must not be treated as a successful token-type check.

   On **disposable owned projects only**, record project A's numeric ID and token,
   then pause a reviewed push immediately after its final numeric project read.
   Rename A and create project B at the old URL with the same expected branch SHA.
   Also test reassignment between the numeric base-SHA read and initial fetch:
   checkout must reject B's differing HEAD before saving `base_sha` or starting
   agents. Repeat with hostile global/system Git URL rewrites; authenticated Git
   must remain HTTPS and redirects must remain disabled.
   Resume the push: A's token must be denied permission to write B, and B's refs
   must remain unchanged. Restart against A's current URL with the original numeric
   binding; normal reviewed publication must succeed. Also reject a redirect from
   token self-information or a numeric project endpoint. Record instance/version,
   token role/scopes (never its value), both numeric IDs and before/after refs.
   These live checks are required acceptance evidence; credential-free tests only
   establish the adapter contract, not the server's receive-pack permissions.
4. On an existing sandbox MR, use the adapter's read methods to inspect CI SHA/status and
   discussion metadata. To read Epic children, use its **group namespace** and
   **Work Item IID**, rather than a REST Epic database ID. For example on the
   trusted host, substitute the sandbox identifiers in this read-only snippet:

   ```python
   from oh_factory.gitlab import GitLab

   adapter = GitLab("group/subgroup/sandbox", "FACTORY_GITLAB_TOKEN",
                    "https://gitlab.example/api/v4")
   print(adapter.pipelines(7))
   print(adapter.discussions(7))
   print(adapter.get_work_item("group", 5))
   print(adapter.children("group", 5))
   ```

   Confirm the Epic's immediate children and their project/namespace identities
   match GitLab. A supported Task with no children must return `[]`; Task type
   alone is **not** an unsupported-capability check. Missing-widget and missing-
   schema errors are tested with explicit offline fixtures. If this instance
   actually lacks those capabilities, check that the error tells the operator to
   inspect its version, tier, namespace features and permissions.
5. Record instance version/tier, model IDs, sandbox issue/MR links, observed
   hierarchy and CI results, and which steps passed. Do not report live acceptance
   without running this procedure. Set publication back to dry-run afterward.

## 7. OpenHands Automation dry-run

Follow the [pinned automation install and smoke procedure](automation.md#operator-smoke-and-evidence)
on a dedicated sandbox runner. Record the poll or installed event recipe run ID, reviewed SHA,
stage attempts, replay outcome and write gate result. Authenticated desktop, browser, live webhook
and publication acceptance are pending. Issue #26 owns the timeout teardown and checkout handoff.
