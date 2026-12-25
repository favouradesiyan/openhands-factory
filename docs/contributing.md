# Contributing

[Documentation index](README.md) · [Architecture](architecture.md) · [AGENTS.md](../AGENTS.md)

## Reuse first

Survey the [OpenHands SDK](https://github.com/OpenHands/software-agent-sdk) and
[extensions skills](https://github.com/OpenHands/extensions/tree/main/skills) before
adding behavior. Plans must name what is reused and explain any new factory code.
This repository adds per-role model selection and durable coordination; do not
reimplement upstream agents, scheduling, ticket stations or generic SCM clients.
Keep pinned vendored provenance/licenses current when changing reused helpers.

## Local workflow

Use a descriptive or ticket-based branch whose name does not contain `codex`.
Use Conventional Commits for commits and squash merge titles, for example
`fix(delivery): retain review feedback on resume`. Keep each change bounded and
preserve unrelated working files. Implementation stages leave changes uncommitted
and do not push or call real provider/tracker APIs.

Source checkouts are for contributors; operators use the pinned install in
[usage](usage.md).

```sh
git clone https://github.com/favouradesiyan/openhands-factory.git
cd openhands-factory
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest tests/test_config.py tests/test_docs.py
python -m pytest
git diff --check
```

Each checkout/worktree needs its **own** environment and editable install. Some
subprocess tests clear their environment with `env -i`; a shared interpreter can
then import another checkout even if the parent had `PYTHONPATH` set. Verify
`python -c 'import oh_factory; print(oh_factory.__file__)'` points here.

Automated tests are credential-free: fake SCM, local Git repos and fixture ACP
servers. CI runs Python 3.12 on Linux and macOS. Real provider/Docker/SCM acceptance
is separate and opt-in through the [smoke procedure](smoke-procedure.md). Never add
live credentials to CI or mark an unrun acceptance check as passed.

CI explicitly fetches retained commit `2833f33870ed51fed0c0a8f540ba03c3429e4828`
for eight legacy Autofix upgrade cases. This commit is outside the current branch
history, so a shallow checkout alone skips those cases. The fetch and fixture
check must succeed before tests run; no credentials or vendored copy are needed.

## Definition of done

- Read connected callers and preserve validation, ownership and error handling.
- Add focused regression tests for nontrivial behavior and run affected checks.
- Update the affected operator/configuration/security/troubleshooting pages in the
  same PR; this applies to feature issues #3–#9 and #12 as well as follow-up work.
- Keep every TOML example schema-valid. `tests/test_docs.py` loads complete examples
  and documented overlays, checks reference-field coverage and named block codes.
- State what was tested, what still needs live credentials/runtime acceptance and
  any remaining deployment gates. Include upstream reuse/provenance changes.
- Obtain independent review against the final change and exact validation inputs.
  Do not mark a PR ready or merge as a side effect of implementation.

## How the factory builds itself

Use [examples/self-development.toml](../examples/self-development.toml) for tracked
issues and follow the [supervised self-development guide](self-development.md).
It selects the existing SCM Delivery pipeline, so rejected plans block implementation
and publication requires checks and independent review on the same commit.

`examples/factory.toml` is only a manual executor smoke example. Its stages pass
text to the next stage without enforcing delivery review verdicts. A completed
smoke is not evidence of approved work or unattended recovery.

Authors follow the reviewed plan; reviewers verify concrete defects and acceptance
criteria, including source-bound tests. Delivery reviews end with exactly
`VERDICT: APPROVE` or `VERDICT: REJECT`. A green test suite is necessary evidence,
not permission to ignore a valid independent rejection. Carry feedback forward,
fix the defect and review the replacement SHA. The five-repair cap is not a target
number of attempts or a reason to lower review quality.

Release automation is tracked separately in #21. The [release plan](release-plan.md) describes the
proposed supervised 0.0.1 setup and its validation gates; no release workflow is installed yet.
Do not create the first release while backlog and live acceptance gates remain unfinished.
