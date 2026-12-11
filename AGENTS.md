# Agent instructions

## Companion to OpenHands: reuse first

This project is a companion to OpenHands, not a replacement. Reuse the OpenHands SDK, Agent
Server, Agent Canvas, Automations, and the skills in
https://github.com/OpenHands/extensions/tree/main/skills wherever they already do the job.

Custom code is limited to what OpenHands does not provide:
- selecting a model or agent per role (Claude Code, Codex, API profiles), and
- coordinating roles (role pipeline, independent cross-model review, state that survives restarts).

Before designing or coding any issue:
1. Survey the extensions skills and the SDK for existing behavior (for example `github-issue-to-pr`,
   `github-pr-reviewer`, `gitlab-issue-to-mr`, `jira-issue-to-pr`, `github-delivery-watchdog`).
2. In the plan, list what is reused and justify each piece of new custom code.
3. Plan reviewers reject custom code that duplicates an existing skill or SDK feature.

## Working rules
- Use Conventional Commits for every new commit, including squash merge titles:
  `type(scope): description` (scope is optional). For example, `feat(gitlab): support draft MRs`,
  `fix(dashboard): bound log redaction`, or `docs: clarify setup`.
- Mark breaking changes with `!` after the type/scope or a `BREAKING CHANGE:` footer.
- Never create a Git branch whose name contains `codex`; use a ticket-based or descriptive name.
- Run tests with `python -m pytest`; tests must be credential-free.
- Do not commit, push, or call real provider or GitHub APIs from an implementation stage.
- Keep authentication out of config, prompts, and CI.

## Documentation is part of done
- Update affected usage, configuration, security and troubleshooting pages in the same PR
  as behavior changes, including feature issues #3–#9 and #12.
- Keep config examples schema-valid (`python -m pytest tests/test_docs.py`). Document each
  new operator-facing error code and its recovery action.
- Distinguish credential-free verification from live provider/SCM/runtime acceptance.
- Use a separate virtual environment installed from each checkout; subprocess tests that
  clear the environment must not import another checkout's editable package.
