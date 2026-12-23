# Configuration reference

[Documentation index](README.md) · [Usage](usage.md) · [Models](model-matrix.md)

Trusted local TOML is parsed by `src/oh_factory/config.py`; unknown keys are rejected.
Run `oh-factory validate -c PATH` after every edit. Validation checks structure and
cross-references, not credentials or live model/repository access. Use absolute paths
for services; relative paths resolve from the process working directory. No shell
variable expansion occurs inside TOML strings. Workspace handling expands `~`, but
use absolute DB paths because state-path expansion differs between commands.
Credentials are environment-variable names only.

Complete, schema-tested starting points:

| File | Intended use |
| --- | --- |
| [github.toml](../examples/github.toml) | Four-stage GitHub delivery in dry-run; replace repository/model placeholders |
| [gitlab.toml](../examples/gitlab.toml) | GitLab delivery using internal API roles; replace instance/project/model placeholders |
| [mixed.toml](../examples/mixed.toml) | Manual mixed-executor smoke job, without SCM publication |
| [factory.toml](../examples/factory.toml) | Manual self-build role prompts; not a delivery or unattended-service configuration |

An example being schema-valid does not mean its placeholder endpoint or model works.
The [feature/Jira snippets](features.md) and [delivery snippets](delivery.md) are
partial overlays on a configured delivery project, not standalone config files.
Tests load them against representative complete configurations.

## Root (`FactoryConfig`)

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `state_db` | `.oh-factory/state.db` | Persistent local SQLite file outside manual workspaces. Keep config and the adjacent `.manual.lock` outside too |
| `max_active` | `4`, ≥1 | Global simultaneous delivery capacity |
| `profiles` | Required table | Named API/ACP executor definitions |
| `projects` | Required table | Named workspaces, role assignments and delivery policies |
| `jira` | Empty table | Named Jira Cloud intake sites |

## API profile (`ApiProfile`)

Under `[profiles.NAME]`:

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `kind` | Required: `api` | OpenHands `Agent` with SDK LLM calls |
| `model` | Required string | Provider-qualified model ID supported by the endpoint |
| `base_url` | Unset | Optional compatible endpoint URL |
| `api_key_env` | Unset | Name of the environment variable carrying the model key |
| `fallback` | `[]` | Ordered API profile names, expanded depth-first |

API fallback uses SDK per-call behavior. Each candidate needs its own valid
model/endpoint and runtime credentials. Repeated model/endpoint pairs cannot
provide independent fallback. Response model identity is checked for reviewers.

## ACP profile (`AcpProfile`)

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `kind` | Required: `acp` | OpenHands `ACPAgent` with a native provider adapter |
| `provider` | Required | A name in pinned SDK `ACP_PROVIDERS`, e.g. `codex` or `claude-code` |
| `auth` | `native` | `native` login or `api_key`; key mode must be supported by the preset |
| `api_key_env` | Provider preset | Override key-variable name for API-key authentication |
| `base_url` | Unset | Provider gateway override where supported by the SDK |
| `command` | SDK preset argv | Optional nonempty trusted argv list; no shell string |
| `model` | Unset | Exact server model selector; explicit identity is recommended |
| `fallback` | `[]` | Ordered ACP profile names |
| `num_retries` | `2`, 0–10 | Bounded transient-availability retries, separate from task repair |
| `retry_backoff` | `1`, 0–60 seconds | Base delay for exponential backoff. A restart preserves the remaining wait. |
| `cooldown` | `900`, >0 seconds | Saved profile unavailability interval when no stronger reset evidence applies |
| `partial_work` | `preserve` | Manual primary roles require `preserve`. Delivery `reset` requires a verified clean baseline and safe discard |
| `startup_timeout` | `120` seconds | SDK adapter startup timeout |
| `prompt_timeout` | `1800` seconds | SDK prompt timeout; timeout does not prove process drain |

The coordinator applies `cooldown` when a verified usage limit or exhausted
outage has no valid future reset. The longest active expiry wins across jobs.
No setting permits another writer while drain is required.

A chain cannot mix API and ACP profiles, contain cycles, duplicate direct fallback
entries or refer to an unknown profile. A reviewer candidate that contributed to
its author's work is skipped. Availability fallback never overrides review,
identity, checkout or drain failures. See [fallback contracts](fallback-sdk-prerequisites.md).

## Role assignment (`RoleAssignment`)

Under `[projects.NAME.roles]`, `planner = "PROFILE"` is shorthand for
`planner = { profile = "PROFILE" }`.

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `profile` | Required | Primary named profile |
| `model` | Profile model | Optional role-level model override |
| `fallback` | Profile chain | Optional role-level chain override; `[]` disables profile fallback for the role |

The override selects the requested model for that role; candidates still undergo
verified effective identity and independent-review checks.

## Stage (`Stage`)

Under `[[projects.NAME.stages]]`:

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `name` | Required | Unique stage name within a project |
| `role` | Required | Key from the project's `roles` table |
| `prompt` | Required | Template using `{task}`, `{previous_stage}`, `{previous_output}` |

Manual projects default to `implement` and `review`. Delivery projects always use
`planner`, `plan_reviewer`, `implementer`, `diff_reviewer` in that order, each with
the matching role name. Omit `stages` for delivery; arbitrary pipelines are not
accepted there. The delivery coordinator constructs its own evidence-bound prompts.

## Project (`Project`)

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `workspace` | `.` | Existing dedicated manual directory outside managed checkout/scan roots, or parent of isolated delivery checkouts |
| `scm` | Unset | `github` or `gitlab` enables delivery; unset is a manual smoke pipeline |
| `gitlab_api_url` | `https://gitlab.com/api/v4` | Credential-free HTTPS API root; supports self-managed path prefixes |
| `repo` | Required for SCM | GitHub `owner/repo`; GitLab path or quoted positive numeric project ID |
| `token_env` | Required for SCM | Publisher-token variable name |
| `base_branch` | `main` | Target base; must not begin with `-` |
| `ready_label` | `factory:ready` | Exact admission label, nonempty for SCM |
| `publication` | `dry-run` | `enabled` permits supervised branch/draft publication after all gates |
| `watchdog_statuses` | `false` | GitHub only: publish exact-commit local test/review statuses for the upstream watchdog when publication is enabled. Autofix also requires discovery and repaired-replay evidence. Requires Commit statuses write permission; see [handoff limits](interop.md#after-the-factory-review-and-delivery-watchdog) |
| `branch_prefix` | `factory/` | Reserved bot prefix ending `/`; letters/digits/underscore/hyphen; no `codex` |
| `checks` | `[]`; nonempty for SCM | Shell commands in the isolated checkout, using the [minimal check environment](security.md#credentials-and-environment). Keep output well under 200,000 characters so review prompts fit the redaction bound |
| `check_timeout` | `600`, >0 seconds | Timeout for each check invocation |
| `initial_max_repairs` | `5`, 0–5 | Shared initial repair reservations, including explicit requirements retries: three normal plus two buffer; `0` opts out for new deliveries |
| `lease_seconds` | `120`, ≥1 | Owned renewable delivery lease duration |
| `max_active` | `2`, ≥1 | Capacity for this actual target project |
| `feature` | Defaults below | Feature graph policy |
| `feedback` | Defaults below | Published-draft repair policy |
| `autofix` | Defaults below | Functional defect discovery policy |
| `jira_comments` | `false` | Opt in to status comments for routed Jira work |
| `roles` | Required table | Assign profiles to stage roles, and hunter/verifier when using Autofix |
| `stages` | Mode defaults above | Ordered manual stages or fixed delivery roles |

Capacity limits compose: a feature cannot exceed global, target project or its own
feature cap. Saved repair policy/budgets cannot be replenished by increasing config.
Changing requirements, destination or evidence inputs requires reconciliation.
The initial cap includes reviewer-only verdict/progress-format corrections. Three
normal reservations precede two buffer reservations; status/dashboard report the
persisted usage, not the configured value on a later restart. Review-progress
reports add no separate retry budget or LLM scorer.

## Feature policy (`FeaturePolicy`)

Under `[projects.NAME.feature]`:

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `tracker_writes` | `false` | Permit creating missing tracker child objects |
| `approval` | `parent-label` | `parent-label` or `approved-spec` |
| `approval_label` | `factory:approved` | Required parent approval label, nonempty |
| `max_active` | `2`, ≥1 | Concurrent children of each feature |

See [manifest format and dependencies](features.md). Closing an issue alone is
not proof that its owned PR/MR merged into the configured base.

## Feedback policy (`FeedbackPolicy`)

Under `[projects.NAME.feedback]`:

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `max_repairs` | `2`, ≥0 | Persisted post-publication repair budget; separate from initial repairs |
| `review_bots` | `{}` | Provider username → positive immutable numeric user ID |

Native current-head provenance is required. A SHA typed in an ordinary comment is
not evidence. A confirmed finding consumes an attempt; duplicate/stale signals do
not replenish or spend it. See [PR-Agent and CI feedback](delivery.md#pr-agent-and-ci-feedback).

## Autofix policy (`AutofixPolicy`)

Under `[projects.NAME.autofix]`:

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Enable discovery on an SCM project |
| `allowed_paths` | `[]`; required if enabled | Explicit relative files/directories; no globs, traversal or `.git` |
| `max_candidates` | `5`, 0–100 | Candidate budget per scan |
| `max_verifications` | `3`, 0–100 | Verification budget per scan |
| `max_outstanding` | `10`, ≥0 | Outstanding findings limit |
| `min_interval` | `3600`, ≥0 seconds | Minimum interval between discovery scans |
| `deadline_seconds` | `600`, >0 seconds | Scan deadline |
| `max_iterations` | `20`, 1–100 | Agent iteration cap |
| `tracker_writes` | `false` | Allow promotion to create an unlabeled issue |
| `server_image` | `ghcr.io/openhands/agent-server:1.67.0-python` | Compatible Docker Agent Server image containing required runtime/adapters |

Configure `hunter` and `verifier` with different API models whose completion
responses report identity. Isolated ACP accepts API-key auth only. Agent Server
1.67.0 lacks turn-bound adapter proof, so those roles cannot pass verification.
Promotion still requires readiness admission before delivery.

## Jira site (`JiraSite`)

Under `[jira.NAME]`; see the [complete validated Jira overlay](features.md#jira-cloud-intake).

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `origin` | Required | Credential-free HTTPS origin without path/query/fragment |
| `email_env` | Required | Dedicated reader-email variable |
| `token_env` | Required | Dedicated Jira API-token variable; distinct from email/publisher/model variables |
| `enabled` | `false` | Poll this site when no site is selected explicitly |
| `live_acceptance` | Empty | Required nonempty recorded acceptance reference before enabling |
| `reader_account_id` | Required | Stable Jira account identity |
| `comment_author_account_id` | Required | Expected account for status-comment ownership |
| `ready_label` | Required | Exact Jira readiness label |
| `epic_type_id` | Required | Positive numeric ID string |
| `story_type_id` | Required | Positive numeric ID string, distinct from other type IDs |
| `subtask_type_id` | Required | Positive numeric ID string, distinct from other type IDs |
| `hierarchy` | Required: `expression-child-issues` | Supported hierarchy contract |
| `closing_read` | Required: `verified-updated-revision` | Supported revision recheck contract |
| `acceptance_field` | Required | `description` or `customfield_N` |
| `dependency_links` | Required table | Positive link type ID → `inward` or `outward` |
| `routes` | Required list | Project/component to configured delivery-project mappings |
| `max_new_per_run` | `5`, 1–100 | New intake bound per poll |

## Jira route (`JiraRoute`)

Under `[[jira.NAME.routes]]`:

| Key | Default / requirement | Meaning |
| --- | --- | --- |
| `project_key` | Required | Uppercase Jira project key |
| `component_id` | Unset | Optional positive numeric ID string |
| `project` | Required | Existing SCM project name in this TOML |

Duplicate routes and duplicate site origins are rejected. Jira routes can target
GitHub or GitLab projects, including both in one graph. GitLab targets require a
unique verified API origin and numeric project ID before source claims. Keep
`parent-label` approval on the root: Jira fields cannot grant approval. GitLab
mirror descriptions quote Jira text to prevent quick actions; original source
requirements are retained. Site-specific live acceptance and GitLab publication
verification remain required before enabling unattended delivery.
