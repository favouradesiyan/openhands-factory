# OpenHands extensions reuse

`gitlab.py` extracts `_request` and `GitLab.__init__/request/pages/path` from
`skills/gitlab-mr-reviewer/scripts/common.py`, commit
`c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8` of
https://github.com/OpenHands/extensions (MIT; see LICENSE).
The PRD refiner shares this helper. The issue-to-MR skill uses the same REST
request/pagination conventions.

Local changes: require an explicit publisher token rather than resolving Cloud
credentials; use a per-request opener that rejects cross-origin redirects
(including HTTPS downgrade) before credentials can be forwarded. Project REST and token
self-identity requests also reject same-origin redirects before forwarding credentials or bodies. No global
urllib state is changed. No automation setup, discovery, or agent runtime is
vendored.

Optional `read` and `handlers` arguments let a caller stream one response and add
urllib handlers to that request's opener, with the same authentication, timeout and
redirect policy. Only failed-job traces use them. The trace header and framing checks,
completeness check and redaction are local code in `oh_factory/gitlab.py`, not upstream behavior.

`feedback_checks.py` extracts unchanged methods from two scripts at the same
extensions pin `c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8` (MIT; see LICENSE):
- `skills/github-delivery-watchdog/scripts/worker.py`: `DeliveryWatchdog.ci_passed`.
- `skills/github-pr-reviewer/scripts/worker.py`: `_check_app_identity`,
  `_check_run_order`, `_workflow_run_order`, `_latest_by_group`,
  `_latest_check_runs`, `_classify_runs`, and their classification constants.

Class names are local containers; method bodies are unchanged. Callers inject
transport and configuration. No merge actions, automation setup, agent runtimes,
or upstream credential discovery are imported. Workflow candidates use the
watchdog's workflow/event/branch grouping with the reviewer's generic selector.
The adapter supplies a complete validated workflow inventory to the watchdog and
groups check runs with the generic selector by name and numeric app ID rather
than the upstream slug-first fallback.

`jira.py` extracts `extract_adf_text`, the ready search request, the timestamp
parser, and the ADF comment payload from `skills/jira-issue-to-pr/scripts/main.py`
at the same pin (MIT; see LICENSE). The caller owns transport, pagination,
durable baseline and processed IDs, dispatch, and write policy. No upstream
credential discovery, response logging, or dispatch code is included.


`github_client.py` comes from `skills/github/scripts/github_client.py` at
`c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8` of
https://github.com/OpenHands/extensions (MIT; see LICENSE). It is unmodified except
for these local transport safeguards: a per-request same-origin HTTPS redirect
handler (all write redirects are refused), and bounded numeric pagination following `rel="next"` even through empty
pages. Repeated Link headers are combined before pagination decisions. Link target
URLs are never followed. An optional `expected_status` argument checks the status
before reading the body (issue creates require HTTP 201); other callers and the
two-value return contract are unchanged. Optional `opener` and `read` arguments support
raw job-log downloads in `oh_factory/job_log.py`, and the same-origin check is a named
function, `same_api_origin`. That download is a local adaptation: upstream at
`249254e38baf8246f673b7191e6617a3be44ac94` (surveyed 23 December 2026) is still JSON-only,
so the pin is unchanged. The factory uses `github_request`,
`github_paginate` and `GitHubRepository.dependencies_complete`; it never constructs
`GitHubRepository` or invokes credential discovery. Verification is credential-free;
live GitHub acceptance remains a later maintainer step.

`skills/factory-code-review/SKILL.md` adapts `skills/code-review/SKILL.md`
from the same extensions pin `c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8`
(MIT; see LICENSE). The decision standard and review workflow are reused.
Local changes rename the skill/trigger, restrict it to supplied/local exact-commit
pre-publication evidence, forbid edits and remote actions, and retain the factory's
`VERDICT` contract. Human-review gates reject automatic approval. Upstream hosting,
dependency-update policy, risk summary, output and PR-comment footer sections are
omitted because they belong to subsequent hosted review, not this stage.
