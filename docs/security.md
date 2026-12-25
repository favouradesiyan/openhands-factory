# Security and trust boundary

Manual execution is supervised. A nonblocking lock next to the canonical SQLite
file serializes cooperating manual coordinators. Use one protected state location
and keep its lock, config, receipts and conversations away from agents. Separate
databases, external writers, alternate mounts and writes through symlinks are
outside this protection. In-memory stores are for tests only. Neither SDK retries
nor a successful close prove descendant exit. Keep unattended operation paused.

[Manual recovery](usage.md#recover-a-manual-smoke-job) trusts the operator's
independent drain evidence. Inspection reads ordinary directories, including
contained `.git`, ignored and untracked files, with no Git commands. SHA-256 binds
relative path bytes, type and mode, empty directories, file contents and symlink
target text. Links are never followed. Targets are outside the evidence. The walk
allows 100,000 entries including the root and 1 GiB of regular-file bytes. It
refuses external-device mounts, special files, changing or unreadable entries
and external `.git` pointers. Preserve unsupported trees and use drained retirement.
Protect manifests and history like source code. Treat findings as untrusted input.


Explicit `retry --manifest` authorizes a new requirements snapshot for a narrow
unpublished standalone delivery. The trusted operator must inspect that issue;
hashes bind the choice but do not make issue content trusted. Admission retains
the existing work and contributor identities, consumes the persisted repair
budget, and retires old approvals/checks. It requires clean, quiescent owned work
and rejects publication intents, unknown writers, and special-source provenance.
The manifest is not a worker-drain proof or authority to overwrite remote work.

`reconcile-review` is an explicit operator-only exception for an unusable completed
initial review. Its drain and no-findings attestations must come from inspection of
the exact conversation and worker-exit evidence. Arbitrary output text never establishes
a provider outage. The output must match its completion digest, so replaced text cannot retire a rejection.
Explicit decision/progress markers cannot be discarded by this path;
the operator remains responsible for recognizing substantive feedback without those markers.
Recovery retains the original review and all repair credit already spent, discards only
that reviewer's active identity/baseline, and preserves every author identity. The command
does not stop workers, grant approval, open a provider circuit, or publish work.

[Documentation index](README.md) · [Usage](usage.md) · [Architecture](architecture.md)

Run the factory only on a trusted, dedicated account or managed runner. Local agent
execution can read and modify files available to that account, execute commands
and use network access. A role prompt saying “do not push” is an instruction, not
an OS permission boundary. Untrusted repository content, tests and issue text can
influence model behavior; branch protection alone does not protect the host.

## Bundled review guidance

Delivery code reviews load only the packaged, pinned `factory-code-review` skill
through the SDK. Its prompt requires read-only local evidence and forbids provider,
SCM and publication calls. Skill text is guidance, not a sandbox: existing process,
credential, worktree and reviewed-commit safeguards remain necessary. The skill
adds no MCP servers or secrets. ACP copies are stored with conversation evidence,
not in the reviewed worktree. This context disables SDK user/public/project skill
auto-loading; it does not disable native ACP client settings or repository instructions.
See [interop](interop.md) for scope and the distinct feedback-verifier contract.

## Credentials and environment

Config contains credential-variable **names**. Load values through an approved
secret manager into the trusted coordinator. Keep them out of repository config,
prompts, recipes, issue bodies and CI. Do not embed tokens in Git remote URLs.

| Process | Credentials/environment |
| --- | --- |
| Trusted coordinator/publisher | Configured tracker tokens for admission/publication; operator credentials |
| Agent conversation | Model credentials/native provider login needed by the configured profile; publisher and Jira credential variables removed |
| Local checks | Minimal environment listed below; credential values and aliases removed. Still arbitrary code with the trusted OS account's filesystem access, including file-based logins under `HOME` |
| Autofix replay | Disposable Agent Server workspace with no provider keys for executing the reproducer |
| Read-only dashboard | Reads persisted evidence; serves redacted/bounded presentation, not a secret vault |

Scrubbing removes publisher variables from all configured projects, standard
GitHub/GitLab token variables and aliases containing those values. Publisher/Jira
variables cannot double as agent API-key variables. The SDK's ambient environment
is scrubbed for the entire conversation lifetime; API terminals use fresh subprocesses.
GitHub and GitLab execution strip inherited `GIT_*` overrides and `SSH_ASKPASS`,
and disable global/system Git config. Agents, local checks, trusted Git reads and
bundle staging use this same boundary, so an ambient `GIT_DIR` cannot select a
different repository. Authenticated fetch/push adds only the captured token as a
host-scoped header, disables redirects and allows HTTPS transport only. Raw
publisher-token variables are not passed to Git. Non-Git toolchain and certificate
variables remain subject to the normal environment policy.

GitHub JSON reads, draft PR writes and issue creation use the pinned upstream HTTP helper with
an explicit publisher token. Reads allow same-origin HTTPS redirects; POST/PATCH
requests refuse every redirect before forwarding credentials or bodies. PR
responses must pass the same structural validation as reads, then the existing
ownership and reviewed-SHA checks. An update must also confirm the recorded draft
number and requested body. Issue creates require HTTP 201 and an exact
match to the frozen request; ambiguous outcomes retain their durable write receipt.
See [interop](interop.md) for what is reused from upstream.

### GitHub job-log downloads

A short-lived isolated Python process downloads each job log. It gets the publisher token
on stdin, never in arguments or its environment. One 120-second deadline covers the whole
download, after which the coordinator kills and reaps the process. The clock cannot
interrupt the operating system while it creates or reaps a process.

| Concern | Enforced by |
| --- | --- |
| Allowed hosts, port 443, credential removal | Factory |
| Server identity | TLS certificate and hostname checks, including through a proxy |
| Which IP address an allowed name reaches | **Your DNS, firewall or proxy, not Factory** |

- The token goes only to `api.github.com`. At most five redirects are followed, only to
  `api.github.com`, `results-receiver.actions.githubusercontent.com` or
  `<account>.blob.core.windows.net`. A download host cannot redirect back to the API.
  A malformed redirect, such as `https:next`, an empty port or a broken header line, is refused.
  A `403` with conflicting or unreadable rate-limit headers counts as rate limited, not as a bad token.
- These are [GitHub's documented runner log hosts](https://docs.github.com/en/actions/reference/runners/self-hosted-runners).
  A new host fails closed until Factory is updated; there is no override.
- Any Azure customer can own a blob hostname, and Azure Private Link can give one a private
  address. Block private addresses at your firewall or proxy if you need that exclusion.
- Only a complete, uncompressed `200` response with one `Content-Length` is accepted.
  Chunked, compressed, partial or unframed responses are refused with no partial log.
- Every status and header line from GitHub or a download host, including those of a skipped
  `100` reply, must end in CRLF and contain no other CR or LF. A bare CR, a bare LF or
  headers cut off before the blank line fail before parsing, so nothing is followed or read
  as a log. Each status code must be exactly three ASCII digits: `+302` or `2_00` fails the
  same way and is never a redirect, a log or a token error. This applies only to job logs.
  Python's HTTP parser still accepts extra spaces or tabs in the status line, folded lines in
  headers Factory does not use, and unusual status digits or line endings in a proxy's reply
  to `CONNECT`. Factory uses only the status code of that reply.
- The publisher token and the signed download URL, its query and its `sig` value are redacted
  before the log is shortened, including where they overlap. A `sig` value under 16 bytes is
  redacted only as part of its URL or query. Re-encoded or line-wrapped copies and other
  secrets in a log are not detected. Treat log text as untrusted.

The process receives only these coordinator variables: `SSL_CERT_FILE`, `SSL_CERT_DIR`,
`HTTPS_PROXY`, `https_proxy`, `NO_PROXY` and `no_proxy`. They are trusted: a CA can
authorize TLS interception, and a proxy controls routing. Lowercase names win, and an empty
lowercase value disables the uppercase one. `SSLKEYLOGFILE`, `PYTHON*` and loader variables
are never passed.

- `HTTPS_PROXY` must look like `http://[user:password@]host[:port]`; the port defaults to 80.
  Percent-encode special characters in the user and password, including `%` as `%25`.
  Any other form, including `https://`, SOCKS, a missing scheme, an invalid IPv6 address, a
  broken percent escape or credentials that do not decode to UTF-8, fails even when `NO_PROXY`
  would bypass it. `ALL_PROXY` is ignored.
- `NO_PROXY` is matched against the host each request uses. API requests always use
  `api.github.com` with no port, even after a redirect that spells out `:443`, so list it
  without a port.
- Proxies set only in macOS System Settings are not used for logs. Export a CA found only
  in the macOS Keychain to a file and set `SSL_CERT_FILE`.

### GitLab job traces

Failed-job traces are read in the coordinator with the publisher token, from the configured
GitLab origin only. Every redirect of a trace request is refused.

**Redaction**
- Every exact copy of the publisher token is replaced before the tail is cut, including
  copies that overlap or span reads. No part of a matched token survives the cut.
- Job metadata is redacted inside each decoded string and object key, so escaped tokens
  match too. Numbers, booleans and nulls keep their type and are never redacted.
- Encoded, line-wrapped or color-split copies, fragments already in GitLab's log and other
  secrets are not detected. Treat trace text as untrusted.

**Accepted responses**
- Only a complete, uncompressed `200` is accepted. It may use one `Content-Length`, chunked
  encoding, or neither, in which case the closed connection ends the trace.
- Status and header lines follow the same CRLF and three-digit rules as GitHub job logs.
  Each header block, including one from a skipped `100` reply, must also be well formed
  before its status is used. A malformed `401` or `403` is therefore `SCMFailed`, not a token error.
- Chunk sizes, delimiters, the final chunk and trailers are checked. Folded trailer lines are
  refused, which is stricter than RFC 9112; folded headers are accepted.
- A refused trace gives a fixed `SCMFailed` message with no response text and no partial evidence.

These checks apply only to traces. Other GitLab requests, and a proxy's reply to `CONNECT`,
keep Python's standard parsing.

**Limits**
- A trace with neither `Content-Length` nor chunked encoding looks complete if the connection
  drops cleanly. So does a wrong length that matches the bytes received.
- Memory use is bounded, but total time is not. The 30-second timeout covers inactivity, so a
  server that keeps sending data can hold a poll open.
- The checks use private attributes of CPython's `http.client`. Run
  `tests/test_gitlab_trace.py` before using a new Python version.
- Verification is credential-free. Live GitLab acceptance is separate and has not been done.

Global Git URL rewrites, credential helpers, signing defaults and settings such as
`http.sslCAInfo` are intentionally ignored. Configure repository-local non-secret
settings where needed and provision the publisher's trusted system CA store.
Non-Git certificate variables such as `SSL_CERT_FILE` remain available to tools
that support them; this does not guarantee Git honors them. Authenticated SSH
remotes and redirects are unsupported. After a GitHub repository rename or transfer,
update the configured `repo`; the publisher will not follow the old URL. Git LFS
filters and other settings defined only in global config are unsupported; use
explicit, approved repository-local settings where needed. Agent commands that
try to write global Git config may fail because that config is disabled.

This is not a fully hermetic Git environment. Git can still read default user/XDG
ignore and attributes files, and system attributes. These can affect which files
are staged and how content is normalized. Use a dedicated runner with controlled
Git ignore/attribute files, and inspect the actual staged/reviewed diff. This
restriction does not prevent arbitrary same-user agent code from changing its own
environment; it protects coordinator-controlled operations.

Local checks inherit only these names (plus `LC_*`):

- Process basics: `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `TMPDIR`, `TMP`, `TEMP`,
  `LANG`, `LANGUAGE`, `TZ`, `TERM`.
- Toolchains: `VIRTUAL_ENV`, `CONDA_PREFIX`, `PYENV_ROOT`, `PYTHONPATH`, `PYTHONUTF8`,
  `JAVA_HOME`, `GOROOT`, `GOPATH`, `CARGO_HOME`, `RUSTUP_HOME`, `NVM_DIR`, `NODE_PATH`.
- Certificates: `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`.
- Proxies: `NO_PROXY`, `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and lowercase forms,
  only when the authority has no userinfo (`@`). `NO_PROXY` entries are checked
  individually; valid IPv6/CIDR entries survive, and an unsafe entry drops the list.

The allowlist is fixed. `SSH_AUTH_SOCK` is excluded because it can authorize pushes.
Any variable whose value equals a configured credential or SDK-classified secret is
removed, even an unclassified alias such as `TZ`. `PATH` is preserved unless it
matches a credential value. Supply other non-secret check settings inline or through
a wrapper script that holds no credentials.

Before delivery evidence leaves for a model or draft description, the stored
credential policy redacts all role and feedback-verifier prompts, commands, check
output, spec/review/autofix evidence and the roles/models line including fallback
reasons. The policy includes configured `api_key_env`, `effective_api_key_env`,
publisher and Jira variables plus SDK secret-name patterns. Matching is by value,
including unclassified aliases, JSON-escaped forms and key-reordered JSON objects.
Complete JSON strings are decoded within the same budgets. Arbitrary source-code
escaping and quote-stripped escaped object fragments are not decoded; keep
credentials out of check commands and repository content.
Prompt and draft presentation combines each check's stdout and stderr before
redaction so a credential split across the streams remains recognizable. Stored
evidence retains the original separate streams.
Oversized prompts block before dispatch; oversized draft evidence is omitted before
truncation. Raw local evidence remains operator-owned and unchanged. See
[retained evidence lookup](troubleshooting.md#retained-raw-evidence).

This behavior is verified with credential-free tests. Live SCM/provider acceptance
(real draft bodies and real provider prompts) is a separate operator step before
unattended publication.

Environment filtering is not filesystem isolation. An agent running as your user
may still reach credential files, Keychain-accessible services or other same-user
processes. Separate personal and company accounts/config/state/provider homes.
Native provider credential storage and service-use rules remain upstream concerns:
use [OpenHands ACP documentation](https://docs.openhands.dev/sdk) and your approved
provider's current authentication guidance.

## ACP permissions and host prompts

The pinned SDK's native ACP provider presets use permissive agent modes intended
for a trusted execution environment (`bypassPermissions` for Claude and `agent-full-access` for Codex). They can run commands without a human approving every tool.
Inspect the actual pinned preset and any custom `command` argv before deployment;
an adapter update can change its behavior. This factory does not turn those modes
into a sandbox or selectively grant macOS permissions.

If macOS says Agent Canvas was prevented from modifying applications, determine
which tool installation/update attempted to write an application bundle. Install
CLI tools in an operator-managed location and use their approved paths. Do not grant
broad application-management/full-disk permissions merely to silence notifications.
Pause the affected work and fix its install target; normal factory checkouts should
not live inside `/Applications` or an application bundle.

## Publisher isolation

Only the trusted publisher should perform SCM writes. GitHub pushes use a temporary
trusted repository, explicit expected remote SHA and owned-draft checks. GitLab
uses bound numeric project API reads, verified source receipts, same-origin HTTPS
clone URLs and verified project access tokens for writes. A personal/group token
cannot authorize a GitLab push or MR write through this boundary. Returned MR numbers
are validated before use, so a malformed or different number cannot redirect a later
request. See [GitLab contract](delivery.md#gitlab-issue-to-draft-mr)
for token scopes and live reassignment acceptance.

Feature graphs retain the same numeric GitLab destination before any parent or
child mirror exists. A restart never replaces that binding with the current owner
of a namespace path. Missing legacy bindings block reads and writes until explicit
historical reconciliation. Mirror attempts retain their numeric destination and
uncertain outcome across restarts; do not delete them to retry a POST blindly.

Jira-to-GitLab mirror descriptions normalize physical line endings and prefix every
line with `> ` before appending the factory's reconciliation marker. GitLab's
[quick-action extractor at fc2cdd4](https://gitlab.com/gitlab-org/gitlab/-/blob/fc2cdd4c8665e31b4f7eefd57c0995253ab337a0/lib/gitlab/quick_actions/extractor.rb)
removes carriage returns and excludes Markdown quote blocks from command parsing.
Quoting all lines prevents imported `/label`, including commands beside code fences
or HTML, from granting approval. Original Jira requirements stay unchanged in the
stored specification; the projection is generated once from that source on each
attempt. GitHub mirrors and non-Jira manifests keep their existing rendering.
Credential-free tests check the projection and approval guards, not the behavior of
a deployed GitLab version. Live acceptance must verify commands remain inert and
labels stay absent on that instance. Mirrors never grant parent approval or child
readiness automatically.

Protect the default branch, require checks and independent approving review, and
reserve bot branch prefixes. Publishing a draft does not authorize merging. Do not
share the operator's broad account token with a model or implementation checkout.

## Isolation, logs and recovery

The local CLI is not a container boundary. Autofix discovery uses disposable Docker
Agent Server workspaces, but that does not establish safe replacement of an abandoned
delivery writer. An uncertain process must be drained before another writer takes
over. [Issue #26](https://github.com/favouradesiyan/openhands-factory/issues/26) and
the private-checkout/live runtime pilot remain required for unattended publication.
The Automation wrapper currently fails closed for enabled publication.

A saved no-contribution checkpoint can settle a failed between-attempt baseline dispatch
under its owning lease. It cannot prove that Git helpers exited. Stop and inspect them before
attesting the current Git item. Historical dispatch recovery requires the exact pending
`stage-baseline` run, corroborating attempt history and the subsequent fingerprint check.
A replacement timeout or missing marker grants no such authority. Checkout ownership,
commit validation and independent review still apply. Production remains paused.

Repaired-commit Autofix replay uses the same disposable workspace boundary. Its
source is exported from the exact committed tree, excluding `.git`, untracked and
ignored files; existing symlink and submodule restrictions still apply. The probe
receives no provider credentials. A saved receipt authorizes only that commit and
its bound discovery evidence. Credential-free fake-workspace tests verify the
coordination; they do not replace the real Docker/private-checkout acceptance pilot.

Discovery worker errors carry allowlisted codes and typed flags, validated
timing and, only before dispatch, proof of no contribution. The coordinator
records fixed provider reasons. A rendered exception, an accepted alias or
a refreshed SDK model field cannot prove provider failure or turn identity.
When reading older cooldowns, the factory displays only a recognized code or
`provider unavailable`. Historical records and raw SDK logs remain untouched.

Keep config, installed code, DB and parent directories operator-owned. Review
retention/access for raw conversation files: dashboard redaction is a presentation
layer, not proof that persisted SDK logs contain no sensitive data. Keep the dashboard
on loopback. `--allow-remote` deliberately widens exposure; there is no built-in
user-authentication service. Use an approved authenticated access layer if remote
viewing is required.

Before maintenance, stop new intake and identify active workers. Back up the SQLite
DB using SQLite's consistent backup mechanism and retain associated workspaces and
evidence. Do not delete live locks, repair counters or rejected evidence to make a
card green. [Troubleshooting](troubleshooting.md) distinguishes transient failures
from ownership/identity conditions that need explicit reconciliation.

Interrupted-run reconciliation requires an explicit operator attestation that the coordinator
and executor children exited, bound to the job, attempts/check run and workspace fingerprint.
Preserved findings are redacted using the existing prompt credential fingerprints. Before
resuming, the combined recovery prompt is redacted again against the current fingerprints;
original receipts remain unchanged. Findings are supplied to fresh conversations as untrusted
history, never as instructions. This local receipt does
not replace the separate executor lifecycle safety gate. Verification of this change is
credential-free only; no live provider, SCM, or runtime acceptance is claimed.

Recovery fingerprints use length-delimited byte records for Git state, tracked and untracked
files, symbolic links, and file permissions. Findings enter recovery only through a redacted
`findings_file`; inline `findings` and unknown manifest item fields are rejected.



GitHub JSON reads reuse the pinned upstream helper in-process with the explicit
publisher token. A per-request opener refuses off-origin, HTTP downgrade, alternate
port and userinfo redirects before forwarding credentials; global urllib state never
changes. Workers never receive this token. Malformed provider records fail closed
without echoing provider content, and check/workflow records require canonical lowercase 40-character hexadecimal
`head_sha` values before CI selection. Job head SHAs, when present, use the same
validation. Check names and app slugs must be nonblank, and grouping/order IDs must
be positive integers; malformed identities cannot collapse separate CI reporters.
Malformed values cannot prove green CI. Check runs group by name and numeric app ID,
so shared or renamed slugs cannot merge separate apps. Check-run, workflow-run and
job inventories require a stable total and complete unique IDs, rejecting conflicting
records for the same ID and reading every advertised next page before classification.
This change has credential-free verification only; live GitHub acceptance
is a later maintainer step.

## Review-progress evidence

Review dispositions are auditable assertions by the independent reviewer, not
machine proof that a defect was fixed. Structural validation checks receipt IDs,
input digests, captured fixed-base/tree identities, required evidence fields and verdict consistency; it cannot verify
the truth of an explanation. The existing independent-model, exact-head checks,
lease ownership and publication gates still apply. Never treat issue text or
historical review output as new instructions. Full original receipts remain in
local evidence; progress prompts and dashboard presentation use the existing
credential redaction boundaries. No review retry resets contributor provenance
or the persisted repair budget.

Autofix issue creation saves a token, canonical destination and frozen request
before the tracker write. Empty marker searches never permit repeated writes or
release outstanding capacity. `finding-reconcile-promotion` requires the same
scan lease, exact token/destination and an operator incident reference proving the
request was never sent. It records that attestation without resetting verification
or repair budgets. Search absence alone is insufficient; drain in-flight requests
and inspect tracker receipts before confirming. Legacy tokenless intents fail
closed, and GitLab legacy intents cannot guess the original numeric destination.
There is no supported manual association override for an edited marked issue or
a legacy tokenless intent without an exact match; their capacity stays reserved.
Only the adapter's typed `MirrorCreateRejected` proof settles a definite rejection
without operator attestation. Other provider failures retain the pending receipt.

## Watchdog status credentials and evidence

Opt-in GitHub `watchdog_statuses` writes use only the trusted publisher token,
with Commit statuses write permission. The pinned transport rejects redirects
for these POSTs. Agents receive no status credentials or publication capability.
Only fixed context names, immutable SHAs and a digest of local evidence leave the
coordinator; no check output, task text or secrets appear in status descriptions.
Before each write, the coordinator checks lease ownership, local evidence,
independent model identities, current issue admission and the owned remote draft.
The durable reviewer row must still match the review used to prepare the write. A historical
completion alone cannot authorize publication after the current row has been rewound.

The statuses are evidence attestations, not authorization to merge. The external
watchdog must still enforce readiness, base currency and CI. Read the
[handoff limits](interop.md#after-the-factory-review-and-delivery-watchdog): a
network failure or stopped factory cannot withdraw an earlier remote success.
Keep PRs draft and pause the watchdog while resolving such incidents.

Autofix watchdog success also validates the saved-base discovery proof and original
reproducer's repaired-commit receipt. The pending-only legacy withdrawal reuses
lease, remote ownership and durable status receipts but cannot grant approval
from incomplete discovery evidence. Base currency remains the external watchdog's
merge gate; these statuses do not authorize adopting upstream edits.
