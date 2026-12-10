`github_client.py` is unmodified from OpenHands/extensions commit
c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8, skills/github/scripts/github_client.py.
Source: https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/github/scripts/github_client.py
MIT license: LICENSE in this directory.

Only GitHubRepository.dependencies_complete is called, with an injected completion
callback that records references and always continues. The repository class is
never constructed and its authentication or transport functions are never called.
Keep this module intact when updating the pin; test the adapter before upgrading.

`feedback_checks.py` contains the pinned watchdog CI gate and reviewer selection
helpers. See NOTICE.md and docs/feedback-plan.md for sources and reuse boundaries.

The Jira extracts provide ADF text and comment payloads, ready-ticket JQL and
timestamp handling for the factory's explicit and polled Jira intake.
