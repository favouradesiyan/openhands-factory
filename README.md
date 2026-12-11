# oh-factory

A companion to [OpenHands](https://github.com/OpenHands/software-agent-sdk) that
assigns different models to planning, implementation and independent review, and
keeps their progress and evidence across restarts. OpenHands provides the agents,
Agent Server and automation infrastructure; this project coordinates the roles.

Like a Kora-style software factory, it connects tasks, checks and review into a
repeatable workflow. It is not a replacement for OpenHands or a claim of feature
parity with Kora. It produces reviewed **draft** changes; maintainers control merges.

| Workflow | Input → result | Guide |
| --- | --- | --- |
| Issue to draft | Ready GitHub/GitLab issue → plan → implementation → checks → independent review → draft PR/MR | [Usage](docs/usage.md), [delivery contracts](docs/delivery.md) |
| Feature/epic | Approved spec or Jira epic → dependency graph → bounded parallel changes | [Features and Jira](docs/features.md) |
| Autofix | Allowed source paths → independently reproduced defect → admitted issue → draft repair | [Discovery](docs/delivery.md#functional-defect-discovery) |

## Requirements and install

Use a dedicated trusted Mac or Linux account with Python 3.12+, Git and the tools
needed to test your target repository. SDK-default ACP adapters also need Node.js
and `npx`. GitHub delivery needs `gh`. Docker and a compatible Agent Server image
are additional requirements for Autofix discovery.

```sh
git clone https://github.com/favouradesiyan/openhands-factory.git
cd openhands-factory
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
```

For a deployed runner, pin a reviewed commit and keep the installation separate
from agent workspaces. Follow [upstream SDK installation](https://docs.openhands.dev/sdk)
for SDK/platform requirements; see [security](docs/security.md) before granting access.

## Five-minute configuration check

From the installed checkout:

```sh
cp examples/github.toml factory.local.toml
# Edit factory.local.toml: sandbox repo, models, credential-variable names,
# absolute state/workspace paths and the repo's actual check commands.
oh-factory validate -c factory.local.toml
oh-factory doctor -c factory.local.toml --project sandbox
```

`validate` needs no credentials. `doctor` checks local credential presence and
saved cooldowns; it does not contact the model or validate publisher permissions.
For `doctor` to pass, sign in to the configured native CLI or provide the named
API-key variables in the runner environment. Never paste secrets into TOML.

With a disposable sandbox issue labelled `factory:ready`, valid tracker access
and two independent model identities configured:

```sh
oh-factory tick -c factory.local.toml --project sandbox
oh-factory status -c factory.local.toml --job-id sandbox:issue-3
oh-factory serve -c factory.local.toml
```

Replace `3` with the issue number reported by `tick`. The dashboard is at
<http://127.0.0.1:8080>. Default **dry-run prevents branch/draft publication**;
it still reads the tracker, invokes real models, writes a local checkout and runs
its tests. Model execution can take longer than five minutes. The [step-by-step
guide](docs/usage.md) covers credentials, expected output and supervised publication.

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
