# Local run dashboard

```sh
oh-factory serve -c examples/mixed.toml --state-db .oh-factory/state.db
# http://127.0.0.1:8080
oh-factory serve -c examples/github.toml --stale-after 1800 --no-notifications
```

The database must already exist. The server opens SQLite in read-only mode and
never migrates it. The coordinator applies an additive migration on its next
start: a `runs` record, a `stage_events` table, stage timing/usage/log fields, and
an environment fingerprint registry. Existing jobs, deliveries and attempt history
remain intact. Legacy databases are also readable before the coordinator restarts;
missing historical timing, usage and default models remain unknown.

The page refreshes every three seconds. It shows runs from manual CLI jobs,
`tick`, `submit`, and scheduler invocations sharing the same database. Select a
run for output, checks, evidence, attempts, stage events and a tail of the last
200 SDK events. The run header shows the current stage and completed stage
count alongside the overall status. Open an attempt's evidence to see its
recorded detail. Polling preserves open and closed panels, keyboard focus, and
scroll position on the current page.

The run list and details link recorded issue sources when the URL passes
dashboard validation and redaction. New manual jobs show “Manual brief”.
Historical jobs with ambiguous provenance show “Source unknown”, including after
migration. Known local branch names appear as text before publication. “Last
confirmed draft” and “Last confirmed branch” describe persisted publication
evidence, which can outlast a blocked repair and become stale on the remote.
Links can be unavailable when metadata is incomplete or fails redaction.

The Agents and models view lists each role’s primary profile/model and ordered
fallbacks, including role overrides. Reviewers skip models that contributed to the
work. It uses the same credential preflight as `doctor`; local readiness does not
prove remaining provider quota. Configured models are shown there; completed stage records show the model reported by ACP when
available, including provider defaults. Usage is null when the SDK has not
reported it. Failure snapshots retain available usage before closing the SDK
conversation. Stage usage describes the latest attempt; earlier snapshots remain
in stage events.

The server handles connections in separate threads so an idle browser connection
does not pause API refreshes or notification polling.

Elapsed time starts at intake (before checkout for deliveries). Last activity is
the latest persisted lifecycle/stage update or running conversation event-file
mtime. A running run becomes `stale` after `--stale-after` seconds without that
activity (default 900). Lease renewals alone are not activity. A slow silent turn,
checkout, check or publication can therefore become stale. Stale is a view of
health, not a failed run or a request to stop the worker. Delivery retries enter
running state again and completion requires successful publication or a finished
dry run, even after every agent stage completes.
When a manual job resumes after its final stage was saved but before its run was
marked complete, the coordinator repairs the completion record without rerunning
stages. Repeating a completed job preserves its completion timestamp and history.

On macOS, the server polls health every two seconds even with no browser open
and requests a notification when a run transitions to blocked, stale, completed,
published or dry-run. Existing states at server startup establish the baseline;
notifications are deduplicated in memory until the next transition. Messages use
fixed text with no task or log contents. macOS notification settings and the
logged-in desktop session determine whether they appear. `--no-notifications`
disables them; other platforms omit them.

## Shared JSON API

All endpoints accept GET and HEAD only. Writes are rejected; no run control or
filesystem browser is exposed. Responses disable caching and have no CORS grant.

| Endpoint | Response |
| --- | --- |
| `/api/runs` | Run summaries, source/parent links, branch/draft links, lifecycle and health |
| `/api/run?id=RUN_KEY` | Summary plus stages, attempts/evidence, stage events and checks |
| `/api/log?id=RUN_KEY&stage=STAGE_KEY` | Last 200 SDK events for that stage, or `available: false` |
| `/api/agents` | Explicit profile/model/provider/readiness fields and project role assignments |

Use each summary's opaque `run_key` for navigation and the stage's opaque
`stage_key` for log requests. These handles remain usable when display identifiers
or sequence numbers are redacted. Original job IDs, stage names and numeric stage
sequences are also accepted for local scripts.
Times are Unix seconds; durations are seconds; costs are SDK-reported USD.
Missing or unusable times appear as a dash. Both run endpoints emit strict JSON
and return unusable numeric response values as null after redaction.

## Safety

Binding defaults to `127.0.0.1`; `localhost` and numeric loopback addresses are
accepted. Non-loopback IPs require the explicit `--allow-remote` flag. This server
has no authentication; remote exposure is an operator decision. It rejects
foreign Host headers on loopback and serves only the fixed static bundle and API.
The page uses text nodes for agent output and only HTTP(S) links. No provider or
SCM write APIs are called by the dashboard.

The API never serializes profile commands, base URLs, authentication config,
conversation settings or process environment maps. At coordinator startup it
captures SHA-256 fingerprints and lengths of nonempty environment values,
including short values, arbitrary variable names and JSON-escaped forms. JSON
objects and arrays also receive a canonical fingerprint with sorted keys and
compact separators, so whitespace and key-order changes do not bypass masking.
Only recognized public shell settings (shell level, standard
pager/editor choices, boolean runtime flags and known npm lifecycle names) are exempt; unexpected values under those names are still
fingerprinted. The registry contains no values or variable names and is never served. Presentation
redaction uses those fingerprints plus the server's current environment, so a
scheduler's secrets remain redacted when the dashboard starts in a different
shell. It also masks credential assignments and complete Authorization header
values (including credentials absent from the environment) before generic
assignment redaction, and reuses
the SDK text-secret and URL-credential redactors. Native-login `accessToken`,
`refreshToken` and other token fields are masked even when absent from the
environment, in structured data and text assignments. Token usage counts remain
visible. Output, errors, evidence, checks and event tails
all pass through redaction. JSON-valued credentials are matched before decoding
and compared in canonical form afterward, including objects and arrays embedded
in larger JSON output or prefixed error/log messages. Complete JSON fragments in
prose are recursively sanitized, including JSON strings containing further
encoded objects or arrays. Matching structured
evidence values are masked too; matching numbers, booleans and null values are
also masked after decoding. Unmatched scalars retain their original types.
Presentation work is bounded: ordinary metadata strings over 8,192 characters are
omitted whole, with a 262,144-character response budget and a 262,144-window
fingerprint-scan budget. Stage output has a separate 32 KiB stored-value limit,
checked before reading its SQLite payload, and a bounded independent redaction
budget. The entire admitted output is redacted before displaying a preview of
at most 6,144 characters. Values that exceed a budget show an omission notice;
raw text is never cut where it could expose part of a credential. Log files are read at most
32 KiB per event, with the SDK unreadable-event placeholder for larger events;
`/api/log` reports `truncated: true` when content is omitted, prioritizing the
newest events when a cold cache exceeds the budget. Persisted artifacts
remain intact. Unchanged sanitized strings are cached across refreshes with
hashed content/policy keys, at most 512 entries and four million characters.
Capturing new fingerprints invalidates earlier cache entries.
The log panel keeps its last safe text and load time during a disconnect, retries
on refresh, and displays newer readable events even when a sibling event is damaged.
Pending log requests remain owned across navigation; returning to the same run
waits for the old request to settle before starting a fresh one, and ignores its
old-route response. Oversized event directories and unsafe paths have explicit
unavailable states rather than appearing as empty captures.
Fingerprinting environment values intentionally favors
privacy and may also mask ordinary words or paths. The on-disk database and SDK
artifacts remain trusted local data, not sanitized exports; protect their access.
Navigation checks use the remaining response budget after ordinary evidence
has been redacted. SCM URLs with query strings are omitted. Other links must
pass redaction in both their original and percent-decoded forms.
Log reads are restricted to the recorded conversation's events directory beside
the database and reject symlinks and paths outside that directory.

## Browser verification

Serve a disposable SQLite fixture and inspect it in Chrome at 1280×800 and
375×812. Compare link labels and destinations on the list and detail with the
read-only API. Include a source-unknown run, an unpublished branch, and a run
with zero and invalid timestamps.

In a run with two reviews, use Tab and Enter to open the earlier attempt and
compare its evidence to the API. Open another panel, close a running log, and
scroll both the page and an open log. Append an attempt and a stage, then allow
two polls. Check the new status, focus, disclosure states and both scroll
positions. Close the earlier evidence with Space and check the next poll.
Repeat with a reduced redaction budget and a rotated fingerprint. Missing links
should render as text while the open review evidence remains readable. Change
runs during a pending refresh to check that only the selected run renders.

## Reuse assessment and implementation scope

The [roadmap](https://github.com/favouradesiyan/openhands-factory/issues/1),
[`canvas-extension-api`](https://github.com/OpenHands/extensions/tree/main/skills/canvas-extension-api),
[`agent-canvas-environment`](https://github.com/OpenHands/extensions/tree/main/skills/agent-canvas-environment),
and installed SDK 1.67.0 were surveyed before implementation. Canvas can show
Agent Server conversation events and model metadata, and supports a factory page
through its routed App API. The current executors use local SDK conversations,
not Agent Server conversations. Moving execution to Agent Server is issue #8;
it would not retrospectively surface existing local runs, delivery-only checkout
failures, cross-conversation role attempts, or publication status in Canvas.

Reused components:

- SDK `Agent`, `ACPAgent`, conversation persistence, reported `current_model_id`,
  `ConversationStats` and its combined metrics; execution remains unchanged.
- SDK `EventLog(...)[-200:]` and `LocalFileStore` for ordering, slicing and damaged
  event handling, plus `redact_url_credentials_in_text` for credential URLs and
  `redact_text_secrets` for quoted and escaped credential fields in text.
- Existing SQLite jobs, stages, attempts, deliveries and owned leases; existing
  `doctor` preflight (`check_profile`) for readiness.
- Existing extension stations (`github-issue-to-pr`, `github-pr-reviewer`,
  `github-delivery-watchdog`) remain the issue/review/publication integrations
  described in [interop.md](interop.md); this view adds no competing workflows.

Custom code is confined to durable factory lifecycle/stage metadata, safe
presentation of local coordinator state, the small standard-library HTTP API and
static page, factory health transitions, and macOS notification delivery. These
fill the gap for local runs and factory coordination not represented by an Agent
Server conversation. No new dependency, agent runtime, event-file parser,
conversation control, scheduling service, or Canvas transport is introduced. A
later Canvas App can consume the same JSON through an authenticated deployment
bridge without replacing the coordinator or reimplementing event decoding.

A running delivery, feedback child, or autofix run immediately projects as `stale` when
its governing lease is absent or expired, with `stale_reason: "lease_missing"` and
“no live lease; worker exit not proven”. Feedback uses the parent issue's lease even in
the detail view; autofix uses its scan lease. Inactivity remains `stale_reason: "inactive"`.
These are read-only projections: the dashboard neither terminates nor resumes workers.
Delivery detail includes interrupted items and active recovery receipts for operator follow-up.
