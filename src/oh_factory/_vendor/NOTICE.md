# OpenHands extensions reuse

`gitlab.py` extracts `_request` and `GitLab.__init__/request/pages/path` from
`skills/gitlab-mr-reviewer/scripts/common.py`, commit
`c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8` of
https://github.com/OpenHands/extensions (MIT; see LICENSE).
The PRD refiner shares this helper. The issue-to-MR skill uses the same REST
request/pagination conventions.

Local changes: require an explicit publisher token rather than resolving Cloud
credentials; use a per-request opener that rejects cross-origin redirects
(including HTTPS downgrade) before credentials can be forwarded. No global
urllib state is changed. No automation setup, discovery, or agent runtime is
vendored.
