# Supervised self-development

[Documentation index](README.md) · [Automation](automation.md) · [Model selection](model-matrix.md)

Use [examples/self-development.toml](../examples/self-development.toml) for tracked
issues in this repository. Its `scm = "github"` selects the existing Delivery
pipeline: plan → independent plan review → implementation → checks → independent
diff review → optional draft publication. A rejected plan returns feedback to the
planner; implementation starts only after approval. Checks and diff approval must
bind to the same commit before a draft can be published.

The template requests Claude Opus 5.6 (`opus`) for planning and implementation,
and Claude Sonnet 5.6 (`sonnet`) for reviews. Both use Astra `gpt-6.3-astra`, then
Sol `gpt-6.2-sol` as backups. Separate Claude identities let a healthy Claude
reviewer check an Opus author's work. Reviewers still exclude every model that
contributed retained work. Cooldowns are profile-scoped: an unavailable Opus
does not by itself disable Sonnet; if both are unavailable, Astra can author
and Sol can review independently.
Rejection is not a provider outage and does not trigger provider fallback.
Three repair rounds are the normal target; two more are a buffer within the
persisted five-repair cap shared by the initial delivery. Restarting does not
reset that cap or erase findings.

## Configure one supervised run

1. Install the runner from a reviewed commit containing this template, following
   [installation](../README.md#requirements-and-install). The historical install
   pin in the general guide predates this template; select a reviewed commit that
   contains it and install the runner from that same commit. Keep the installation
   and config outside all agent checkouts. Do not overwrite a running service's
   config or reuse its database for this trial.
2. Copy the template to an operator-owned file, or fetch
   `examples/self-development.toml` from that exact commit without cloning. Set
   absolute `state_db` and `workspace` paths on persistent disk; create the database
   parent directory. The workspace is a dedicated checkout root, not your current
   source checkout. Start with a disposable sandbox repo; set `repo`, `ready_label`
   and repository-specific checks accordingly. Supply test dependencies in the
   check environment and ensure tests import that checkout's code, not another
   checkout's editable installation. See [contributing](contributing.md).
3. Keep `publication = "dry-run"`. Supply the named tracker credential to the
   trusted runner, never in TOML. Authenticate the native model clients under the
   approved policy for this host. Verify the installed client accepts each exact
   selector and reports its actual selection; `doctor` alone does not prove this.
   Older bundled clients may need a trusted launcher configured through `command`
   as described in [the model matrix](model-matrix.md#native-codex-client-versions).
   For both Claude profiles, replace `/absolute/path/to/claude` and
   `/absolute/path/to/npx` in the supplied `command` arrays with the paths from
   `command -v claude` and `command -v npx`. Update Claude Code to **2.1.354 or
   later**, and use **Node 22 or later**. Keep the explicit 5.6 environment settings
   and adapter **0.116.0** pin. These select your native client instead of the
   adapter's bundled client. Removing the command falls back to the older SDK
   default and does not establish 5.6 support. The placeholders deliberately
   require setup; schema validation does not prove executable availability.
   See [the verified Claude setup](model-matrix.md#native-claude-56-setup) for the
   distinction between family selectors and native response versions.
   For both backup profiles, replace the native `codex`, Node and built adapter
   paths as described in [the native backup setup](model-matrix.md#native-codex-client-versions).
   These commands are also mandatory: the SDK's default bundled client predates
   the requested models. Keep adapter installation outside every agent workspace.
4. Set `FACTORY_CONFIG` to the absolute config path and `ISSUE_NUMBER` to one small
   existing, labelled sandbox issue with objective acceptance criteria. Use the
   runner virtual environment's executable:

```sh
"$RUNNER_VENV/bin/oh-factory" validate -c "$FACTORY_CONFIG"
"$RUNNER_VENV/bin/oh-factory" doctor -c "$FACTORY_CONFIG" --project self
"$RUNNER_VENV/bin/oh-factory" submit -c "$FACTORY_CONFIG" --project self --issue "$ISSUE_NUMBER"
"$RUNNER_VENV/bin/oh-factory" status -c "$FACTORY_CONFIG" --job-id "self:issue-$ISSUE_NUMBER"
```

Dry-run still invokes models, edits the isolated checkout and runs checks. It
suppresses remote branch/draft publication. Inspect the stage verdicts, model
provenance, findings, repair receipts and checked/reviewed SHA. Do not substitute
`smoke` for `submit`: the manual executor pipeline does not enforce review verdicts.

After reviewing a successful supervised dry-run and its evidence, an authorized
operator can enable publication in the dedicated config while intake is paused
and workers are confirmed stopped, then submit the same issue. Delivery revalidates
the evidence and remote state; replay should retain one draft. Use the existing
human merge policy. The Automation wrapper still refuses enabled publication.

## What this template does not unblock

This is a configuration and credential-free delivery acceptance change, not a
managed install or unattended rollout. Agent Server and OpenHands Automations
still own runtime execution and scheduling; no new launcher or scheduler is added.
The fresh-machine installation, private checkout, live model/fallback matrix and
desktop pilot in #8 remain pending. Worker shutdown remains #26; reliable isolated
failure/model reporting remains #16/#52. Uncertain writers and unknown authorship
must stop the run even if another model is available.

Keep blocked evidence and repair budgets. Follow [recovery guidance](usage.md)
for audited reconciliation; changing job IDs or increasing limits is not a fix.
The older [factory.toml](../examples/factory.toml) retains its compatibility
selectors solely for manual executor smoke tests and is not the self-development
entry point.
