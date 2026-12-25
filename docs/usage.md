# Operator guide

[Documentation index](README.md) · [Configuration](configuration.md) · [Troubleshooting](troubleshooting.md)

## Intended OpenHands use

The intended entry point is an [OpenHands Automation](automation.md) using the
`plugins/oh-factory` plugin. Today that plugin is a **dry-run-only trigger** over the
**separately installed persistent coordinator** that this guide installs; a complete
managed install is **not shipped yet**. Polling is the supported path for a local or
desktop backend, because a localhost-only desktop cannot receive public webhooks.

## 1. Install on a clean Mac

Install Python 3.12 or later and Git. Git handles publication pushes; GitHub JSON reads,
writes and job logs use pinned HTTP helpers, so GitHub CLI (`gh`) is not needed. Behind a
proxy or private CA, see [job-log network settings](security.md#github-job-log-downloads).
Install Node.js/`npx` for the SDK's default ACP commands. Use the official installers or
your organization's package manager; do not install tools inside the application
bundle of Agent Canvas. Follow [OpenHands SDK setup](https://docs.openhands.dev/sdk)
for its supported runtime requirements.

Operators do not need to clone this repository. Install the runner from a pinned,
reviewed commit:

```sh
# Operator-owned absolute paths outside every agent checkout; adjust as needed.
RUNNER_VENV="$HOME/.local/share/oh-factory/venv"
CONFIG="$HOME/.config/oh-factory/factory.toml"
PLUGIN_SOURCE=https://github.com/favouradesiyan/openhands-factory.git
PLUGIN_SHA=cbbd48eae6ed40fa61f00ce0c34ec3193c36f603   # reviewed pin

python3.12 -m venv "$RUNNER_VENV"
"$RUNNER_VENV/bin/python" -m pip install "oh-factory @ git+${PLUGIN_SOURCE}@${PLUGIN_SHA}"
"$RUNNER_VENV/bin/python" -c 'from importlib.metadata import distribution; import json,sys; assert json.loads(distribution("oh-factory").read_text("direct_url.json"))["vcs_info"]["commit_id"] == sys.argv[1]' "$PLUGIN_SHA"
```

The last command proves the installed revision; re-running the block with the same
SHA is safe for a stopped runner. Use the same SHA as the Automation plugin `ref`.
Source checkouts and the test suite are for contributors ([contributing](contributing.md)). A new machine
still needs the sign-in and sandbox checks below; this guide is not evidence that a
clean-Mac acceptance run has been performed.

### Upgrade an existing runner

The pinned install above includes the Claude 5.6 self-development template,
`retry`, `reconcile-interrupted`, `reconcile-review`, and Autofix watchdog evidence
handoff. It also includes manual workspace admission, drain reconciliation and
retirement. Installing an older pin while following this guide can leave those
commands or behaviors unavailable.

Pause scheduled intake and confirm all coordinators **and their executor children**
have stopped before changing an existing service. Follow the drain guidance for
uncertain workers; a free lease alone is insufficient. Back up the configuration,
SQLite state and run artifacts. Use SQLite's backup API for the database so
uncheckpointed WAL transactions are included; copying only the main `.db` file
can omit retained work. Install the new pin into a **separate** virtual
environment and check its `direct_url.json` revision with the command above.
Validate a copy of the configuration and inspect the new CLI's `--help` before
switching the service's CLI path and the Automation plugin `ref` together. Preserve
existing configuration; compare new examples manually. Do not restart blocked jobs,
reset repair budgets or turn on publication as part of an install upgrade.

Keep the previous environment and backup until the cutover is verified. If state
migration or writes occurred, restoring only the old executable is not a rollback:
stop and drain again, preserve the new evidence, and inspect state compatibility
before using a backed-up copy. Never have old and new coordinators own the same
workspace at once.

## 2. Configure one sandbox

In a new shell, first re-set `RUNNER_VENV`, `CONFIG` and `PLUGIN_SHA` to the same values as
in §1. Fetch the example configuration from the same commit, the first time only. Use
`gitlab.toml` instead of `github.toml` in the URL for GitLab. An existing `$CONFIG`
is never replaced:

```sh
if [ -e "$CONFIG" ]; then
  echo "Keeping existing $CONFIG"
else
  mkdir -p "$(dirname "$CONFIG")"
  curl -fsSL -o "$CONFIG.download" \
    "https://raw.githubusercontent.com/favouradesiyan/openhands-factory/${PLUGIN_SHA}/examples/github.toml" \
    && mv "$CONFIG.download" "$CONFIG"
  chmod go-w "$CONFIG"
fi
# Edit "$CONFIG": sandbox repo, models, credential-variable names,
# absolute state_db/workspace paths and the repo's real check commands.
"$RUNNER_VENV/bin/oh-factory" validate -c "$CONFIG"
```

`validate` needs no credentials. It checks the documented configuration contract,
not your provider account or target repository. Both downloads require the remote
to be readable from the runner; private mirrors and authenticated fetches fall under
[#26](https://github.com/favouradesiyan/openhands-factory/issues/26) and the
private-checkout pilot. To compare against a newer pinned example, download it to a
separate file and merge by hand; never replace a configured `$CONFIG` while the
runner is active (pause intake and drain first).

Edit `$CONFIG`, which must stay outside all agent checkouts, with a text editor.
Replace every placeholder.

- Set the actual repository and base branch. Use a disposable public sandbox for
  the first dry-run. GitLab accepts a quoted numeric project ID or namespace path.
- Use absolute paths for `state_db` and `workspace`. Create their parent directories
  and keep them on persistent local disk. `workspace` is a parent for isolated
  delivery checkouts, not your working repository.
- Set exact provider-supported models for the author and reviewer. They must have
  distinct verified identities. Profile names alone do not make them independent.
- Set `checks` to commands that actually run in the target checkout, including its
  dependency installation strategy. The target repository must provide those tools.
  Checks use a [minimal environment](security.md#credentials-and-environment); set
  extra non-secret settings inline or in a credential-free wrapper. Keep output well
  below 200,000 characters so the full review prompt can be safely redacted.
- Keep `publication = "dry-run"`, `initial_max_repairs = 5` and a dedicated branch
  prefix. Config and state are trusted operator inputs; agents must not edit them.

For example, store personal config/state under `~/.config/oh-factory/personal/`
and `~/.local/state/oh-factory/personal/`. TOML does not expand `$VARIABLE` in paths. Workspace handling expands `~`, but
state-path handling differs between commands; write real absolute paths for both. Relative paths use the process's
working directory, not the config file's directory.

## 3. Supply credentials and check readiness

In a new shell, re-set `RUNNER_VENV` and `CONFIG` to the same values as in §1
before running the remaining commands in this guide.

Config stores **variable names**, never secrets. Load the publisher token and
model API keys through your approved credential manager into the runner process.
For native ACP authentication, sign in with `codex login` or `claude` as the same
OS user that will execute the runner. The configured provider must permit that
usage. Follow its current terms and your organization's policy; native sign-in
is not a substitute for approved service credentials.

GitHub publication needs Contents and Pull requests write, Issues read and the
native Actions/Checks reads used by feedback. Workflow changes may need additional
workflow permission. A read-only tracker token can be used for a public-repository
dry-run. Private checkout authentication is a separate deployment acceptance step.
For GitLab, read [the project-token requirements](delivery.md#gitlab-issue-to-draft-mr):
enabled Git pushes require a verified project access token, not a broad PAT.

```sh
"$RUNNER_VENV/bin/oh-factory" validate -c "$CONFIG"
"$RUNNER_VENV/bin/oh-factory" doctor -c "$CONFIG" --project sandbox
```

Expected: `validate` prints `OK`; `doctor` prints each role's ordered chain and
`ready` for at least one profile in each chain. It returns nonzero when a role has
no locally usable candidate. A missing secondary profile may be printed as
`BLOCKED` while the command succeeds because another candidate is ready.

`doctor` reads local credentials and saved cooldowns and creates/opens the state
DB. It does not ping providers, confirm model access, test tracker scope, or prove
review independence. A real turn performs protocol identity checks. A model shown
in an app menu may be unavailable to an older ACP adapter/client; see [models](model-matrix.md).

## 4. Run one admitted issue without publication

Create a small issue in your sandbox with a clear outcome, bounded changes and
acceptance checks. Apply the exact configured label (`factory:ready` by default).
Do not label a whole backlog before completing the pilot.

```sh
"$RUNNER_VENV/bin/oh-factory" tick -c "$CONFIG" --project sandbox
```

`tick` selects one eligible issue. To select a particular admitted issue:

```sh
"$RUNNER_VENV/bin/oh-factory" submit -c "$CONFIG" --project sandbox --issue 3
"$RUNNER_VENV/bin/oh-factory" status -c "$CONFIG" --job-id sandbox:issue-3
```

Replace `3` with your issue number. Unlabelled issues are refused. The stages are
planner → plan reviewer → implementer → local checks → diff reviewer. Expect
`dry-run` delivery status with passed checks and a reviewed SHA; no remote branch
or draft is created. Dry-run still consumes model usage, reads tracker data and
runs code locally. Use [security guidance](security.md) before running untrusted code.

## 5. Inspect evidence and publish a draft under supervision

```sh
"$RUNNER_VENV/bin/oh-factory" serve -c "$CONFIG" --port 8080
```

Open <http://127.0.0.1:8080>. Select a run for stages, requested/effective models,
attempts, review output and logs. The dashboard is read-only. A log fetch failure
is not itself proof that the underlying stage failed. Follow [dashboard diagnostics](dashboard.md).

Inspect the source issue, local diff, checks and exact-head independent review.
Complete the relevant [live sandbox smoke procedure](smoke-procedure.md). For a
supervised publication only, set that project's `publication` to `enabled`, then
repeat the same `submit`. It rechecks admission, source requirements, ownership,
checks and review before pushing the same reserved branch and creating/updating
one owned draft. Unexpected remote changes block rather than being overwritten.

A maintainer decides when a draft is ready and when to merge. The factory does not
approve its own PR. The Automation wrapper still rejects unattended publication;
[#26](https://github.com/favouradesiyan/openhands-factory/issues/26) and deployment
acceptance must complete before removing that gate.

## 6. Resume, repair and understand status

- `running`: an active worker may own a lease; inspect its last activity before acting.
- `dry-run`: local delivery passed; no remote draft was published.
- `published`: a draft was published; this does not mean merged or that later CI passed.
- `blocked`: an explicit gate failed. Read the error and the last review/check evidence.
- `pending`/`waiting`: work has not advanced or is waiting for admission/dependencies/capacity.

New deliveries automatically repair rejected plans, failed checks and rejected
code. The initial execution plus **five shared repair reservations** gives three
normal repair rounds and two buffer rounds. Invalid review formatting retries the
reviewer only. Authors and reviewers receive chronological feedback. Model outages
have a separate retry/fallback policy and do not replenish repair budgets.

Repair reviewers must explicitly disposition each prior rejection occurrence with
`addressed`, `unresolved` or `reversed`, citing the acceptance/check/code evidence.
The prompt supplies the `REVIEW_PROGRESS` JSON format and immutable receipt IDs.
Changing plan text alone cannot clear feedback. Reusing an identical or previously
rejected input requires an explicit evidence-backed reversal of that rejection;
a bare approval is sent back to the reviewer for correction. Diff reviews retain
both the commit SHA and the fixed-base/tree identity captured before dispatch.
Returning A → B → A cannot disguise identical content with a new commit SHA.
Historical reviews are not retroactively assigned content identity. When an old
diff rejection has no content identity, an `addressed` claim fails closed: inspect
the recorded original commit/base and keep the finding unresolved unless the
independent reviewer can support an explicit reversal. A mere new SHA is not
recovery evidence. Failed checks have no reviewer-reversal exception: an unchanged
repair stops with `InitialRepairNoProgress` before spending further reservations
or rerunning the same checks. Missing/invalid
reports rerun only the reviewer and consume the same saved five-reservation cap.
Valid legacy rejections remain unclassified findings to re-evaluate. Formatting
receipts create no new substantive finding. Structured optional suggestions do
not block acceptance, and genuinely new blockers need an explanation.

`status` and the dashboard show normal/buffer reservations, format corrections,
substantive repairs and each finding's last disposition/evidence. Before buffer
work the role prompt reports usage and asks for progress and the exact remaining
failure. First-pass completion means no repair reservations; within-three means
at most three total reservations, including formatting. These completion metrics
remain unknown until a reviewed commit exists. Repeated findings count identical
feedback occurrences plus explicit repeated `unresolved` dispositions; they do
not claim semantic equivalence. Provider retry/fallback attempts are separate.

In `status`, a `retry` records a scheduled wait. A `fallback` records a handoff
decision or a skipped candidate. A `circuit` attempt records a cooldown while
handoff is blocked. The active list shows each profile's expiry across jobs.
After expiry another eligible job may use that profile. If the original job
shows `WorkspaceDrainRequired`, stop intake and follow the
[drain guidance](troubleshooting.md) even after the cooldown ends.

For isolated discovery use API roles with distinct response-backed models.
Successful turns retain SDK-reported token counts and cost when available.
Only the completion response can establish the API model's identity.
On SDK 1.67.0 an ACP turn can finish without proving its model. Check availability
or change the affected role before retrying discovery.

After resolving a recoverable external condition, retry **the same** `submit` and
job ID with the original state/workspace. Completed evidence is reused only when
its inputs still match. Ordinary `tick` skips most blocked deliveries. It rechecks ordinary GitHub
`DependencyPending` and `DependencyUnavailable` cases on later polls; it is not an
unlimited restart loop. Old deliveries are not automatically enrolled in the new
repair policy. Increasing config limits, changing models, deleting the DB or
inventing a new job ID is not a valid way to bypass a failed review.

A failed or timed-out agent/check may still write. On every delivery path, a turn that
fails without proving it contributed nothing keeps its stage `running`. Retry, fallback,
reset, `submit`, `tick` and restarts all wait until an operator attests the drain.
For `WorkspaceDrainRequired`, stop intake,
identify and drain the old writer, preserve the checkout/evidence and follow the
[recovery guidance](troubleshooting.md). Current code does not prove that an
abandoned process has stopped. Manual `smoke` also stops after any failed dispatch, even if
the executor reports no contribution. See [manual recovery](#recover-a-manual-smoke-job).
Historical failures remain history even when a replacement PR has merged. Use the [archive annotation](troubleshooting.md#dashboard-and-historical-runs)
to hide resolved historical cards while keeping their original evidence; do not
relabel rejected work as a successful review.

## 7. Add a repository or company setup

Before admitting its first issue, confirm:

- An owner approves the repository, model providers, data residency and credentials.
- A dedicated runner account/config/DB/workspace separates it from personal work.
- The repo, base, ready label, reserved branch prefix and token scope are correct.
- Checks work in a fresh checkout with a timeout and the minimal credential-filtered environment.
- Independent reviewer identities and enough fallback capacity are available.
- The sandbox dry-run and supervised draft/restart acceptance have passed.
- Branch protection and a human merge policy are in place.
- Logs/state retention and incident recovery have an owner.

Reuse profile definitions only within the same trust boundary. Separate personal
and work configs, state databases, provider homes/logins, key variables, model
policies and workspaces. A named profile is not a security boundary; a separate
OS account or managed runtime is stronger. Do not point two independent configs
at the same workspace with unrelated state databases.

For dependent work, use [feature import](features.md) rather than launching all
children blindly. Independent admitted issues can run in parallel under global,
project and feature `max_active` limits. Approval and dependency gates still apply.

## 8. Schedule dry-run work

Prefer [OpenHands Automation recipes](automation.md), which pin the installed
revision and share the same state. For a simple trusted-host cron job, use absolute
paths and a dedicated wrapper that loads credentials securely and executes one tick:

```sh
#!/bin/sh
set -eu
cd /absolute/operator/directory
# Load approved credentials here from your credential manager; never echo them.
exec /absolute/runner/.venv/bin/oh-factory tick \
  -c /absolute/operator/dry-run.toml --project sandbox
```

Cron runs non-interactively, so the wrapper uses literal absolute paths; they must
match your `RUNNER_VENV` and the scheduled dry-run config. Use that wrapper from cron, for example `*/15 * * * * /absolute/operator/tick.sh`.
Keep the wrapper/config operator-owned and the scheduled config in dry-run.
For macOS launchd, put the absolute wrapper path in `ProgramArguments`, set
`WorkingDirectory` and `StartInterval`, and use dedicated stdout/stderr log paths.
Do not copy interactive shell assumptions into launchd: it has a different PATH
and no automatic shell-profile environment. Consult [Apple's launchd guide](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)
for the OS service definition.

A sleeping Mac cannot execute agents. Scheduled work may be delayed until wake;
cron misses sleep-time ticks. After wake/restart, inspect status before retrying:
a missed schedule does not authorize stealing a live workspace or resetting a
lease. For reliable service use an always-on managed runner after the handoff gate
and live pilot pass. Keep scheduling and retry policy separate.

To recover a delivery interrupted during an agent turn or checks (including Ctrl-C and
executor errors that leave a stage `running`), first
confirm that its coordinator **and executor children have exited**, retaining their logs and
partial work. Generate a bound manifest:

```sh
oh-factory reconcile-interrupted -c factory.toml --project demo --job-id demo:issue-3 --plan
```

Save the printed JSON. Keep its job, workspace, fingerprint and item identities unchanged.
Set `reason` to a short explanation and set `worker_drain` to an explicit attestation, for
example `{"confirmed":true,"stopped_by":"operator","evidence":"coordinator PID and all recorded executor PIDs exited; logs retained"}`.
Each stage must have exactly one of `"no_findings": true` or `"findings_file": "/path/to/findings.txt"`.
Checks retain their exact run ID, SHA and commands; timed-out checks also retain
`"timed_out": true` in the manifest item. A timeout and a killed process group do not prove
that detached check descendants stopped: independently identify and drain them before
attesting. A timed-out local Git command appears as an item with only `git`, `run_id` and
`operation`; leave it unchanged and follow the [Git timeout steps](troubleshooting.md#local-git-timeouts)
before generating the plan. Apply and then resubmit without editing the checkout:

```sh
oh-factory reconcile-interrupted -c factory.toml --project demo --job-id demo:issue-3 --manifest recovery.json
oh-factory submit -c factory.toml --project demo --issue 3
```

The command checks the checkout lock, recorded identities and fingerprint. The operator's
worker-exit evidence is required: an expired lease or available lock alone is insufficient.
Recovery fingerprinting refuses directory entries reported by Git, including initialized
submodules: the parent diff cannot bind their file contents. Preserve their work and state
for manual reconciliation; do not remove submodules or partial files to bypass this gate.
Reviewers require a clean checkout at their original input; their interrupted attempt is
discarded but retained in history. Writers preserve partial files and unknown contributors.
That preservation lasts until the stage completes, including no-contribution failures,
provider cooldowns and resumed backoff waits; reset policy cannot erase reconciled work.
Enrolled deliveries require a clean checkout and retain the original repair budget/receipts.
Git items are the exception: they allow uncommitted files, which may be a finished author's work.
Inspect those files before attesting, because the factory commits them when it resumes.
Check recovery also requires a clean checkout at the checked SHA. It preserves the entire
failed check checkpoint (including timeout/output) in the recovery receipt and runs fresh
checks on resubmission. Completed agent stages are retained; reconciliation neither spends
nor replenishes the repair budget. This applies to zero-budget deliveries and published
PR repairs as well as enrolled initial deliveries.
Fresh discovery restarts wait until recovered work advances. A fingerprint mismatch can be
resolved by restoring the recorded checkout; do not discard its recovery history.
`smoke` only accepts manual jobs; it cannot bypass reconciliation for delivery, feedback,
feature-scheduled or autofix jobs.

### Recover a manual smoke job

Use one persistent local database and a dedicated existing directory per independent
workspace. Keep the config, database, adjacent lock and recovery JSON outside that
tree. Keep manual work separate from delivery checkouts and Autofix scans. Use
`partial_work = "preserve"` on every primary role. Manual jobs never run baseline
Git, reset or clean. Preflight can select another eligible profile before launch.
Once an attempt starts, even a constructor or sign-in failure requires inspection.

1. Stop intake. Identify and drain the original coordinator, adapters, tools and
   detached descendants across all historical paths. Preserve the directory,
   conversation logs and findings. Verify exit independently **before planning**.
   Wait out an active lease. Neither waiting nor this command stops a worker.
2. From the original working directory, generate a private plan outside the workspace.
   Use the same `--state-db` override on every command if you used one at launch.

```bash
oh-factory reconcile-interrupted -c examples/mixed.toml --project demo --job-id smoke-1 --plan > recovery.json
```

3. Inspect the saved operation, attempt, conversation (possibly null), workspace
   and checkpoint. Inspect retained files and logs. Fill in `reason`, set
   `worker_drain.confirmed` to true and supply nonempty `stopped_by` and `evidence`
   inside `worker_drain`. Include how you verified the coordinator and descendants
   stopped on all historical paths. Put useful retained observations in `findings`
   as plain text without credentials. Leave generated identities unchanged.
4. Apply once, then rerun the original `smoke` command with the same ID, task and
   stages. A new conversation continues the preserved files and findings. Completed
   stages, unknown authors, prior attempts, cooldowns and retry usage remain.

```bash
oh-factory reconcile-interrupted -c examples/mixed.toml --project demo --job-id smoke-1 --manifest recovery.json
```

A receipt reserves the directory and its ancestors and descendants until the next
attempt starts, except between historical jobs sharing one directory (see upgrade cutover).
Failed preflight leaves it available. If files changed, repeat the
drain and inspection to replace the receipt. If application lost its acknowledgement,
inspect `status` and the retained manual history before acting. Old plans cannot replay.

**Reserved IDs.** IDs ending in `:issue-N` belong to delivery, so `smoke` refuses to create
them. A manual job that already has such an ID keeps it: recover, resume or retire it with the
commands above. `submit`, `tick` and feature workers refuse that issue with `JobOwnershipConflict`,
even after the manual job completes or retires. Deliver the task from a new issue.

**Upgrade cutover.** Any incomplete, unbound historical manual or brief job with a
prior attempt blocks manual dispatch across the database, including new IDs. Repeat
the procedure for each reported job. For `action=bind`, verify the configured directory
is the original one, then set `historical_workspace` to true. Never infer this from
today's config. Undispatched jobs can bind normally. Completed legacy jobs stay read-only.

Several historical jobs can share one directory. Bind each with its own plan, historical
confirmation and drain evidence, then resume them one at a time. Their receipts can coexist
only when each job was bound through this cutover and the canonical path, device and inode
match exactly. An unsettled attempt still blocks the others, as do parent, child, moved or
replaced directories. New job IDs wait until every reservation on the directory clears. If
one job changes files, the next stops with `WorkspaceDrainRequired`: drain, inspect and
apply a fresh plan for that job, then rerun it. Retirement is not required.

**Permanent retirement.** If the original location cannot be established, restored or
fingerprinted, preserve the files. After draining all historical writers, generate a
fresh plan with `--plan --retire`. Verify `action=retire`, document why binding or
resumption is unsafe in `reason`, and attest the full drain as above. Apply with
`--manifest` alone. Retirement uses saved evidence without inspecting the old tree,
releases this reservation and permanently disables the ID. It leaves stages, files,
attempts and budgets intact. Other unresolved jobs still gate admission.

### Recover a retained unusable review

Older adapters could save a provider failure as a **completed review**. Automatic fallback
cannot safely infer a provider failure from ordinary output text. For an unpublished,
standalone initial delivery enrolled in repair policy v2, inspect that exact conversation
and confirm it contains no usable decision or findings. Stop the associated workers and
retain evidence of their exit before applying a recovery. The command itself stops nothing.

```sh
oh-factory reconcile-review -c factory.toml --project demo --issue 3 --stage plan_reviewer --plan > review-recovery.json
```

Use `diff_reviewer` for a completed implementation review. The generated plan binds the
saved state, configuration, issue snapshot, review attempt/output/input and clean owned
checkout. Edit only `reason`, `no_findings` and `worker_drain`: provide a nonempty reason,
set `no_findings` to `true`, and supply `confirmed: true`, `stopped_by` and worker-exit
`evidence` in `worker_drain`. Each text field is limited to 2,000 characters. This is an
operator attestation, not something the factory can prove from a message or expired lease.

```sh
oh-factory reconcile-review -c factory.toml --project demo --issue 3 --stage plan_reviewer --manifest review-recovery.json
oh-factory submit -c factory.toml --project demo --issue 3
```

Apply only archives the unusable review and marks its reviewer pending; it starts no worker
and makes no SCM writes. The subsequent `submit` uses normal model independence and fallback.
Original output, model/conversation identity, attempt history and recovery attestations remain
in `review_recoveries` and the attempt log. Completed author work, checks, findings and all
repair reservations remain intact. An exhausted five-repair budget stays exhausted: a fresh
approval can proceed, but another rejection does not get extra repair credit.

The saved output must match the digest recorded when that review completed, and diff recovery requires the
same proof for the plan approval. A review without that digest needs the
[older checkpoint guidance](delivery.md#older-review-checkpoints) instead.

The command refuses any output containing `VERDICT` or `REVIEW_PROGRESS` (including quoted,
lowercase or malformed markers), already admitted/consumed review evidence, changed inputs,
unknown authors, interrupted work and remote publication. Plan recovery requires no prior
implementation attempts. Diff recovery requires the approved plan, completed implementation
and passed checks at the owned commit. Feature, Jira, autofix and legacy unenrolled deliveries
need separate reconciliation. Keep the checkout unchanged until resuming; a changed fingerprint
blocks execution without deleting local work. A lost apply response is safe to inspect:
duplicate application cannot retire the same review twice.


The GitHub JSON transport change has credential-free verification only; live GitHub
acceptance is a later maintainer step.
