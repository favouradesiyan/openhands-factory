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

The request helper also supports streaming a bounded plain-text tail for verified
failed job traces, using the same authentication, timeout and redirect policy.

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

`jira.py` extracts `extract_adf_text`, the ready search request, the timestamp
parser, and the ADF comment payload from `skills/jira-issue-to-pr/scripts/main.py`
at the same pin (MIT; see LICENSE). The caller owns transport, pagination,
durable baseline and processed IDs, dispatch, and write policy. No upstream
credential discovery, response logging, or dispatch code is included.
