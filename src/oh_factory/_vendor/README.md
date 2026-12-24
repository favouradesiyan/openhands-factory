`github_client.py` is unmodified except the documented changes below, from OpenHands/extensions commit
c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8, skills/github/scripts/github_client.py.
Source: https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/github/scripts/github_client.py
MIT license: LICENSE in this directory.

The factory calls `github_request` and `github_paginate` with its explicit publisher
token for JSON GET reads, draft PR POST/PATCH writes and issue POST writes.
The optional `expected_status` argument checks the response status before reading
the body, retaining the upstream two-value return contract. Issue creates require
HTTP 201. The optional `opener` and `read` arguments let `oh_factory.job_log` reuse the
URL, authentication and headers for raw job logs with its own redirect loop; when they
are omitted, JSON behavior is unchanged. `same_api_origin` names the existing redirect
check so both paths share it. Other local changes use a
per-request redirect handler that refuses all write redirects and allows only
same-origin HTTPS read redirects and follow an advertised `rel="next"`, including through empty pages, while
keeping the original API path and bounded numeric pagination. Repeated Link headers
are combined so no advertised next page is lost. No global urllib state
is changed. `GitHubRepository.dependencies_complete` is also called with an injected
completion callback. `GitHubRepository` is never constructed; credential discovery
(`_load_secret`, `_load_cloud_secret`) is not used. Preserve these local safeguards
when upgrading the pin and run the credential-free adapter tests. Live GitHub
acceptance remains a later maintainer step.

`feedback_checks.py` contains the pinned watchdog CI gate and reviewer selection
helpers. See NOTICE.md and docs/feedback-plan.md for sources and reuse boundaries.
The adapter validates complete workflow inventories before giving them to the
watchdog, and uses the generic selector with numeric app IDs for check grouping.

The Jira extracts provide ADF text and comment payloads, ready-ticket JQL and
timestamp handling for the factory's explicit and polled Jira intake.

The bundled `factory-code-review` skill adapts the pinned upstream code-review
standard for the factory's local exact-commit review. The SDK loads the packaged
`SKILL.md`; no runtime download or custom skill parser is used. Preserve the local
verdict, read-only and pre-publication scope when updating it. See NOTICE.md for
provenance and docs/interop.md for the activation boundary.
