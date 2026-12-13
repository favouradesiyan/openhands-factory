# OpenHands implementation handoff

## Worker handoff restriction

Keep unattended checkout reuse and publication blocked. The
[SDK 1.69 archive probe](sdk-169-archive-lifecycle.md) reproduced a successful
archive with a replacement runtime already registered. Before reusing a checkout,
independently verify that all previous writers have stopped and cannot return.
Preserve uncertain workspaces and their history for operator recovery.

## Start here

Open an OpenHands conversation on a trusted local or self-hosted backend. Use a checkout of [favouradesiyan/openhands-factory](https://github.com/favouradesiyan/openhands-factory). Start with [issue #2](https://github.com/favouradesiyan/openhands-factory/issues/2) and read the [roadmap and spec](https://github.com/favouradesiyan/openhands-factory/issues/1).

Paste this into the conversation:

> Implement issue #2 in this checkout. Read the roadmap and the first-pull-request criteria in docs/openhands-handoff.md. Use the released OpenHands Software Agent SDK for both the built-in Agent and ACPAgent. Make Codex and Claude Code ACP selectable per role from the first release, alongside API-backed OpenHands profiles. Add credential-free tests for a mixed run and an actual ACP handshake against a local fixture. Run the tests and report the results. Open a draft PR linked to issue #2 when the available GitHub permissions allow it. Leave any live subscription validation that requires my login as a clearly documented smoke procedure.

The agent you use for this first OpenHands conversation can be Codex, Claude Code, or the built-in OpenHands agent. That conversation bootstraps the coordinator. The coordinator can dispatch additional agents once its runner and intake paths exist.

## First pull request

1. Create an installable Python package for macOS and Linux with an `oh-factory` entry point. Pin compatible OpenHands SDK packages and declare a `test` extra with pytest. Implement config validation and an explicit manual smoke command before adding background scheduling.
2. Define an executor profile per role. Use the OpenHands SDK's `Agent` for API profiles and `ACPAgent` for ACP profiles. Start a fresh conversation per stage. Source supported provider commands or presets from the pinned SDK. Keep launch commands in trusted local config and pass them as an argument vector. Let the provider select its default model unless its ACP settings support a specific override.
3. Add a mixed smoke configuration with three profiles. Use Codex ACP on a trusted host, Claude Code ACP with approved authentication, and an API-backed OpenHands profile for an OpenAI-compatible endpoint. Allow each project to set its own role assignments. The initial smoke run should demonstrate a handoff between an ACP role and a different API-backed role.
4. Use the provider's native credential store for Codex. A missing or expired login should identify the provider and tell the operator how to unblock it. Use Claude credentials approved for the deployment. Anthropic directs developers of products or services to API-key authentication, so document API-authenticated Claude ACP for unattended use. Keep account sessions and publisher credentials out of repository config, agent prompts, and hosted CI.
5. Record separate conversation IDs, role profiles, status, and evidence in SQLite. Start with one coordinator. Test a restart after an interrupted turn and show that completed stages are skipped. Persist the status and error for any blocked stage.
6. Add a local ACP fixture subprocess that implements the minimum JSON-RPC handshake and prompt response expected by the pinned SDK. Test it through the real SDK ACP boundary. Stub the API side for mixed dispatch tests. Include a separate operator smoke procedure for real Codex and Claude Code logins. Report which provider tests actually ran.
7. Run `python -m pip install '.[test]'` and `python -m pytest`. Summarize what works and any outstanding acceptance criteria in the draft PR.

[OpenHands ACP setup](https://docs.openhands.dev/openhands/usage/agent-canvas/acp-agents) · [SDK ACP example](https://github.com/OpenHands/software-agent-sdk/blob/main/examples/01_standalone_sdk/40_acp_agent_example.py) · [Claude Code credential guidance](https://code.claude.com/docs/en/legal-and-compliance)

## After the runner

- Build the [GitHub issue-to-draft path in #3](https://github.com/favouradesiyan/openhands-factory/issues/3) next. Pilot it in a sandbox and verify that review applies to the exact published commit. Exercise a restart after draft creation and confirm it finds the same draft.
- Build the [GitLab adapter in #4](https://github.com/favouradesiyan/openhands-factory/issues/4) around the same interfaces. Validate it against a GitLab sandbox with an approved internal model profile before enabling it on work projects.
- Use the roadmap for Feature, feedback repair, Autofix, Jira intake, and the OpenHands automation wrapper. Keep each issue on its own branch and surface changes in draft PRs.

## Let the factory work on itself

1. **First self-run.** After the GitHub draft path passes in the sandbox, allowlist this repo and use one maintainer-created documentation or test fixture issue with objective acceptance criteria. Start dry and inspect the logs, role assignments, and review evidence. Enable draft publication for that issue once the evidence matches.
2. **Regular issue delivery.** Opt in specific issues with the configured ready label. Use a dedicated bot branch prefix, one active self-run at a time, bounded repair attempts, and human review and merge. Keep dependency upgrades, workflows, publisher permissions, and factory policy files on a separately authorized path.
3. **Autofix pilot.** After the [Autofix implementation in #7](https://github.com/favouradesiyan/openhands-factory/issues/7), seed a failing test or known functional defect in a fixture repo. Require a separate verifier to reproduce it and a repeated scan to deduplicate it. Enable discovery on this repo in report-only mode first. A maintainer can then mark a verified bug ready for the same implementation and review path.
4. **Runner updates.** Run the factory from a known released revision and a separate workspace. Let it propose changes to its own source. Publish a new runner revision through the existing CI and maintainer merge path before the live factory uses it. Track the evidence for each run alongside the draft PR.
