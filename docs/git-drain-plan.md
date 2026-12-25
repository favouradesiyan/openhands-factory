# Local Git timeout recovery (#26)

## Problem

The coordinator runs Git with a 120-second limit. A timeout kills and reaps Git itself, but not
the helpers it started, such as a clean filter configured in the checkout. The factory saved an
ordinary error and no drain marker, so a zero-budget or published-repair delivery could run
another agent, and push, beside a helper that was still writing. Enrolled deliveries had the
same gap after a commit intent was saved. Before that, they stopped with no way to reconcile.

A coordinator killed while Git runs is worse: it never sees a timeout, and Git itself can survive as
well as its helpers. The checkout lock is released and the lease expires, so a successor could
commit, check, review and push beside the old Git. The second part of this change closes that gap for
the factory's own Git between the author's return and the start of checks.

The third part closes it for stage-baseline Git. With `partial_work = "reset"`, the coordinator runs
`status`, `rev-parse`, `ls-tree`, `ls-files`, `reset --hard` and `clean -fd` at stage entry and after a
failed attempt. That reset also ran before the failed attempt's retry or cooldown was saved, so an
interruption lost both.

The fourth part covers a signal that kills Git itself outside those marked windows. The coordinator
detected it, but saved an ordinary `GitFailed` with no drain item. `tick` could then push a published
repair, and `submit` could start the next agent, beside a filter that was still writing.

## Reuse survey

| Surveyed | Decision |
| --- | --- |
| Extensions stations and watchdog (see the [writer handoff survey](writer-handoff-plan.md)) | They do not own this coordinator's host Git processes |
| SDK/Agent Server archive ([probe](sdk-169-archive-lifecycle.md)) | No shutdown proof for host Git children |
| SDK 1.73.1 at `4193e0421bc7cc2de24375888e46ff2985fbf751` (source survey by the root maintainer session for #26, not a probe run) | Host Git is still outside the archive boundary, so an upgrade would not replace the marker |
| SDK `main` at `6603614d36cdc36dd92a9dd5ced50da09edf9b9d`, 33 commits after 1.73.1 (source survey by the root maintainer session on 2026-12-23, not a probe run) | ACP close and confirmation changes do not manage host Git, so the marker is still needed; no upgrade |
| Factory lease, checkout lock, fingerprint, `commit_intent`, repair ledgers | Reused unchanged |
| Factory interrupted items, recovery gate, `reconcile-interrupted`, receipts | Extended with one item kind |

New code is one typed exception (`GitTimeout`), attributes on the existing `GitFailed` error that
record the checkout, the subcommand and whether a signal killed Git, one marker in the saved delivery, one context
manager that records timeouts and signals escaping the normal failure path, one that saves the marker before
post-author, stage-baseline, source-check, publication-gate or receipt-backed checkout Git, a wrapper that saves an enrolled
stage's retry proof with the baseline marker, and one field in the existing `checkout_install`
receipt. The canonical checkout checks reuse that marker and the existing auth recovery flag.
Only the coordinator knows which directory it was about to install or when it will run Git.
Only the factory owns the dispatch transaction. The coordinator identifies a failed reset after
a checkpoint, and the store verifies that checkpoint when blocking or reconciling the stage.
There is no process manager, dependency, database schema, manifest format or configuration change.

## Behavior

- A timeout in the delivery checkout saves `git_timeout` with a run ID, the Git subcommand and the
  time. Arguments and output are not saved. `submit` and `tick` then stop for a drain.
- A signal that kills Git in the delivery checkout saves the same marker and needs the same drain, but
  is still reported as `GitFailed`. Ordinary exits, including 128 and 137, save no marker. Neither does
  a signal in a new clone, a prepared checkout or the temporary publication repository.
- Post-author Git covers the diff policy, staging, commit and diff steps between the author's return
  and the start of checks. Before any of it runs, the factory saves `git_timeout` with a new run ID,
  the operation `post-author` and `pending: true`. If that save fails, no Git runs. It also refuses to
  replace a delivery that changed after the author's completion, including its dispatch.
- The pending marker is cleared once Git has returned: on success, on an ordinary Git or factory
  refusal, and on output that is not valid UTF-8. It stays after a coordinator crash, Ctrl-C, a lost
  lease, a failed clearing save, Git killed by a signal or any other unexpected error. Recovery is the
  same as for a timeout. A signal still reports `GitFailed`, because its helpers may survive.
- For an enrolled delivery without a commit intent, the save that clears the marker also settles the
  author's saved `dispatch`: the author finished and no Git is outstanding. A failed opening save
  settles it too, because no Git ran. After the reported refusal is fixed, `submit` resumes the
  finished work without replaying the author, adding a repair receipt or changing the limit. The usual
  requirements, branch, HEAD and path checks still apply. `tick` does not resume such a refusal.
- If the clearing save fails, both the marker and the dispatch are kept, so a drain is needed.
- With the dispatch settled, `retry` can re-plan changed requirements. It still needs a clean checkout
  at the owned HEAD and consumes a repair round.
- A timeout inside a marked step replaces its own pending marker with a new run ID and the exact
  subcommand, so there is one item to reconcile. The pending marker gates until that save. A later
  timeout keeps an earlier crashed marker under `superseded`.
- A signal inside a marked step keeps that step's own pending marker and run ID. Historical
  `stage-baseline` recovery accepts only that exact marker.
- Stage-baseline Git uses the same pending marker with the operation `stage-baseline`, for delivery
  stages and for the feedback verifier, whose marker is saved on the parent delivery. The saved
  `dispatch` stays during Git. A baseline that needs no Git saves no marker.
- For unpublished v2 initial stages, a failed reset between attempts can settle the dispatch in
  the same owned transaction that blocks the stage and run. It requires the original boundary,
  an advanced pending attempt with exact no-contribution proof, matching retry or fallback history
  and no competing writer or checks. Retry epochs must match. A later preflight fallback can
  preserve the proof. Review can retain a completed author's matching intent at an advanced HEAD.
- Delivery reloads that decision before recording the failure, including a refusal to settle.
  An uncertain retry, marker opening, block or reload stops failure writes. SQLite determines
  what committed. A failed clear restores the pending marker in memory for failure recording.
  A timeout replaces the pending marker only when the terminal delivery save commits.
- After a failed attempt, the retry or fallback record and any cooldown are saved before the reset. If
  that save fails, no reset runs. If the reset fails, the record stays: the used retry is not granted
  again, and a cooling profile is skipped until its cooldown expires.
- For an enrolled delivery, the save that opens a baseline marker also carries the stage's
  no-contribution proof. If nothing has started since the dispatch, it records that. Otherwise it
  copies the proof already in the database, or none; it never creates one for a started attempt.
- Manual jobs now reject `partial_work = "reset"` before dispatch and use
  [manual recovery](usage.md#recover-a-manual-smoke-job). Discovery never resets.
- If an interrupted stage or check already gates the delivery, no Git item is added.
- Another Git timeout, or a signal outside a marked step, replaces the run ID, which voids earlier manifests. The old marker is kept
  under `superseded`.
- The manifest item has exactly `git`, `run_id` and `operation`. A dirty checkout is allowed because
  it may hold a finished author's work; the fingerprint binds it.
- Reconciliation moves the marker into the recovery receipt. The next `submit` checks the
  fingerprint, archives the receipt in `recoveries` and continues. Completed agents are not
  replayed, and budgets do not change. A pending commit intent still needs its exact parent and tree.
- `recoveries` now survives a fresh-evidence restart.
- A timeout in a new clone's own directory adds no `git_timeout`; a retry uses another directory. A timed-out
  network push runs from a temporary repository and keeps using `publication_intent`. Bundling the
  reviewed branch runs in the checkout, so a timeout there does need a drain.
- A prepared checkout is a finished clone that is not installed yet. Before Git verifies it, the
  factory saves `unverified` in its `checkout_install` receipt, and clears it only once Git has
  returned without being killed by a signal. After a timeout, signal-killed Git, crash, lost lease or
  failed save, the next attempt leaves that directory alone and clones into a new one. No drain is
  needed, and budgets do not change. A signal is an ordinary `GitFailed`: once it is recorded, `tick`
  does not resume an ordinary delivery as it does after a recorded timeout, so run `submit`.
- If the old checkout was already parked beside the abandoned directory, it is first moved back and
  verified. If something else occupies its place, delivery stops with `CheckoutRecoveryRequired`
  and moves nothing.
- If replacing an `unverified` checkout is refused, for example by `GitFailed`, `SourceMismatch` or
  `CheckoutRecoveryRequired`, the delivery saves that code in place of the earlier error. The marker
  stays until a new clone's receipt replaces it. For an ordinary delivery `tick` then stops retrying:
  fix the cause and run `submit`. An Autofix delivery can still qualify for a source refresh, so
  `tick` may keep retrying it. Refusals that start from an unmarked receipt are still raised, not saved.
- A timeout in the old checkout or the installed replacement still saves `git_timeout` and needs a drain.

## Canonical checkout verification

The `checkout-install` operation marks three checks at the saved delivery path, only with a
durable `checkout_install` receipt and a real directory there. No marker spans a rename.

1. After restoring the original, verify it under the old `unverified` receipt. Clear the
   marker before cloning again.
2. After verifying the staged checkout and clearing `unverified`, verify the original under
   a marker. Clear it before moving the original aside and installing the replacement.
3. Verify the installed checkout under a fresh marker, including on first delivery. Clear it
   before saving `base_sha` and dropping the receipt.

An interruption of the marked check itself is gated. A helper left by an earlier unmarked check is not detected.
A signal can raise `GitFailed` on resume without saving that error. The pending marker still
gates the next submission. A timeout replaces the marker with the exact command and a new run ID.

Before the gate can replace `SCMAuthRequired` on an unpublished delivery, submission sets
`auth_recovery`. A blocking gate saves it. A resumed installation saves it after validating
identity, requirements and path, before installation starts. A first installation carries it in
the receipt save. Direct reconciliation preserves the same evidence in the transaction that
clears the error, even when a timeout reloaded the durable record. A matching remote without
publication intent still fails with `HeadMismatch`. Publication clears the flag. Older records
that already lost the error cannot be repaired this way.

Intake runs first. An outdated finding can fail with `StaleVerification` before the gate.
With an open Git item the gate reads no checkout and computes no fingerprint. Planning and
applying reconciliation both require the saved path and branch and matching fingerprints.
On the next `submit`, the gate compares once and archives a matching receipt in `recoveries`.
A mismatch retains the attestation until the content is restored. Installation checks the path,
branch, HEAD and cleanliness again. The fingerprint excludes ignored files and the staged
directory. Restore moved, symlinked or switched checkouts before retrying. Submodules or nested
directories that cannot be fingerprinted leave no supported recovery route.

Run `submit` even if intake is scheduled. After reconciliation `tick` skips ordinary blocked
deliveries without a recorded interruption. With a saved installation receipt, discovery can
refresh an Autofix finding after `main` advances. Zero-budget delivery installs the old receipt
and restarts on the new base. Enrolled delivery installs the old receipt but has no supported
route to completion. Three submissions give `InitialRepairConflict`, `StaleVerification`, then
`InitialRepairConflict` again. Without a receipt, reconciliation can leave a blocked delivery
with no error code and no way to refresh. This is why verification before the first clone and
restart preflight still have no advance marker.

## Ordinary enrolled stage entry

Before each incomplete initial stage, the coordinator checks the checkout root, branch, owned
HEAD and clean tree. For an unpublished delivery enrolled in initial repairs, it now saves a
pending `source-check` marker before this Git starts and clears it before dispatch. It reuses
the owned delivery save and the existing Git item and fingerprint. A signal retains that run ID.
A timeout replaces it only if recording succeeds. An ordinary refusal clears the marker when
the save succeeds. A crash just after Git exits can therefore still require a drain.

The caller must match the durable delivery, including review inputs, contributors and repair
history. Only the timestamp and promotion of `auth_recovery` to boolean true after a saved
`SCMAuthRequired` may differ. A read failure, conflict or unconfirmed opening raises
`StateReconciliationError` before checkout Git or another outcome write. The opening save compares
the whole saved delivery again inside its owned transaction, so a change made after that read is
also kept. The transaction still checks the lease even if a successor restored the same values. A
source check can never supply historical stage-baseline proof.

Clearing follows the [publication gate](#publication-gate) rules below, using the same code. If a new owned
read confirms that the marker is still saved, the recorder keeps the refusal code and message, the clearing
failure class and the original marker. If the clear may have committed, or the record is missing,
unreadable or newer, `StateReconciliationError` reports the original code and nothing else is written.
The coordinator no longer writes back a marker that a committed clear removed, so neither a marker nor
the refusal may be saved. If recording fails after a confirmed rollback, only the opening marker can
remain, and a failed run update can leave the run looking active.
Inspect a fresh read and follow the [drain procedure](troubleshooting.md#local-git-timeouts).

### What an inspection may settle

`source-check` and `delivery-gate` markers also carry `inspection: true`. A signal keeps the marker. A
timeout passes the flag on only when it replaces that exact run ID; an unrelated timeout does not take it.
Reconciling a stamped item, or an older item with either operation name, archives the marker but never
settles a finished author's saved dispatch: reading the checkout does not prove that the author's work
was committed. Such a delivery stays blocked after the drain. Post-author Git, exact stage-baseline
proof and older unstamped timeouts keep their rules. The manifest format is unchanged.

A timeout or signal recorded outside the normal failure path, for example during restart preflight or
review recovery, is now saved only over the record just read, or over the earlier confirmed record if the
error carries one. If that read or save cannot be confirmed, the command ends with
`StateReconciliationError` naming the Git failure. This does not add a marker before that Git runs.

## Publication gate

All five gate call sites now run their Git under a pending `delivery-gate` marker: final approval, the
check before the publication intent, the publication guard (push, draft and both watchdog statuses),
feedback entry and the check after the feedback verifier. This applies to zero-budget, enrolled,
published-repair and Autofix deliveries. It reuses `_marked_git`, the source check's comparison with the
saved record, the recovery gate, fingerprints and `start_repair`. The local OpenHands flows surveyed
above do not own host Git, so nothing upstream replaces it. There is no new schema, configuration,
manifest field or budget. The pending receipt's existing `evidence_id` and `model` keys are saved earlier.

| Event | Saved result |
|---|---|
| Opening rolled back | No gate Git and no other write. No marker, so `submit` can continue |
| Opening saved, acknowledgement lost | No gate Git and no other write. The marker requires a drain |
| Ordinary refusal | The marker is cleared and the original code is recorded |
| Crash, interrupt, unexpected error or lost lease during gate Git | The marker stays |
| Git killed by a signal | The same marker and run ID stay |
| Git timeout | A new marker with the exact subcommand, if that save commits |
| Clear rolled back, confirmed by a new read | The marker stays. The original code and the clearing failure class are recorded |
| Clear saved, record unreadable or different | `StateReconciliationError` with the original code. Nothing else is written |
| Record changed after the precheck | `StateReconciliationError` before gate Git. The newer record stays |
| Record changed during Git, or before the refusal is recorded | `StateReconciliationError`, with the refusal's code if there was one. The newer record and marker stay |

Stage-baseline and post-author Git follow the same rule. Their marker opens and clears only over the record read
beforehand, and a timeout, signal or failed clear is recorded only over the last confirmed marker. An
enrolled baseline allows one difference from its working record: the retry proof that the coordinator saves separately.

After a saved clear there may be no marker, and none is claimed. Writing one back could overwrite newer
state, so the coordinator does not try.

A settled draft resumes through feedback and watchdog handoff after any interruption or error. A draft
number, exact review, checks and owned remote head are required. A reconciled record without its
number, review or passing checks stops before any agent, normally with `PublicationBlocked`, on every
submission until the evidence is restored; a changed remote stops with `HeadMismatch`. A recorded verifier
must match its current attempt, input commit, saved verdict, model and the contributors saved when it
finished. A completed child or attempt also requires that receipt: restoring an earlier receipt cannot
bypass validation. The completed verifier and parent receipt are saved in the same owned transaction,
so a crash between agent return and the next gate retains both. The receipt's finding must match its
key and child task before reuse. Settled check evidence requires one successful command result per recorded command,
including for watchdog handoff; a saved `passed` flag alone is insufficient.

## Limits

- The drain is an operator attestation. Nothing here finds or stops a helper.
- Advance markers cover post-author Git, stage-baseline Git, receipt-backed checkout checks, the
  ordinary enrolled source check and the publication gate above. The source check excludes Autofix,
  zero-budget work and retained publication evidence even without a URL. Finished-commit resume and
  failed-check repair admission have no marker, and nothing here protects remote writes or their
  acknowledgement. Polling, retry inspection, the branch check at the start of a submission,
  repaired-commit replay checks, diff capture before review, later checkout reads, checks and push
  bundling can lose evidence on a crash, lost lease or failed save. Manual jobs are never marked.
- **A failed or unconfirmed first marker save after Git dies gives no guarantee.** It applies to signals and timeouts.
  If SQLite rolled the save back, or the ownership read before it failed, saved state is unchanged and
  has no new marker. Unless an earlier one is still saved, the next owner can then push, start an agent, move the checkout or accept an older
  attestation. If the save committed and only its acknowledgement was lost, the marker gates. Receipts,
  budgets and attempts are unchanged in every case. The operator must
  [stop and drain](troubleshooting.md#database-error-after-git-was-killed) even if no marker survives.
  These remaining windows can still admit a successor beside a live helper. Unattended recovery remains unsafe.
- Gate and reconciliation fingerprinting have no advance marker. The gate records timeouts and
  signals, reconciliation does not.
- For older advanced blocked dispatches, only explicit reconciliation of the sole current pending
  `stage-baseline` item with its exact run ID and the same durable evidence can settle the dispatch.
  A replacement subcommand, archived or superseded marker, absent marker or missing proof cannot
  establish that history. The fingerprint gate still applies after reconciliation.
- An enrolled delivery is also stuck if the coordinator dies after a non-contributing attempt is
  settled but before its retry or fallback record is saved. No reset has started at that point.
- If no attempt has started in a stage, resuming does not reset an already captured baseline again.
  Inspect the tree for late helper output before attesting.
- A later reset can delete late untracked output. Preserve it outside the checkout before planning.
- An enrolled delivery whose coordinator dies after the author's completion is saved, but before the
  pending marker is saved, stays blocked with no item to reconcile. The same happens if both the
  opening save and the save that records its failure fail before either is stored.
- Enrolled deliveries that older versions left with a finished author, a saved dispatch and no marker
  also stay blocked. Their Git may have run unmarked, so nothing is converted.
- Edits made to the checkout while a returned refusal is blocked are not fingerprinted, so they can
  enter the author's commit. Checks and review still cover that exact commit.
- A crash after Git finished but before the marker was cleared asks for a drain that was not needed.
- Only a signal that kills Git itself is detected. If a filter or helper dies and Git exits with an
  ordinary error, its surviving children are not noticed.
- A coordinator crash during restart preflight records nothing. An immediate `submit` or `tick` can
  move the original beside a live helper.
- Before the first clone, a crash leaves no evidence. A retry can clone and move the original beside a
  helper. A timeout or signal gates, but the delivery can become stranded if `main` advances after
  reconciliation.
- Legacy adoption can start agents beside a helper after a crash. Timeouts and signals during
  adoption and restart preflight are recorded.
- After an unexpected error in post-author or stage-baseline Git, the saved code is that error's own. The next `submit`
  reports `WorkspaceDrainRequired`; `tick` may skip the delivery because it is already blocked.
- Timeouts and signals before the lease is held are not recorded. This includes polling and the first read that
  `submit` makes for a published legacy Autofix delivery when no marker exists. An existing marker
  now refuses reacquisition before checkout Git, but that does not protect an otherwise unmarked read.
- Timeouts and signals during `reconcile-interrupted`, `retry --plan` and `reconcile-review --plan` are
  not recorded. Check for helpers and generate a fresh plan after any of them.
- A Git timeout or signal while a stage or check item is open does not change that item's identity. Check for
  Git helpers too before attesting, and discard a manifest generated before the timeout.
- A timeout or signal caught outside normal failure recording saves the marker but leaves the displayed status
  unchanged until the next `submit` reaches the recovery gate.
- Helpers left by a Git command that succeeded are not detected.
- Abandoning a clone or prepared checkout isolates only writes that stay inside that directory. It is a sibling
  of the delivery checkout, so a helper that writes to a sibling path, an absolute path or a shared
  store outside it is not contained.
- Abandoned directories are neither removed nor listed in `previous_checkouts`. Repeated timeouts
  under `tick`, and refused clones that an Autofix delivery retries, use more disk space each time.
- Receipts saved by older versions have no `unverified` marker, and older versions ignore it. Inspect
  blocked installations before upgrading or downgrading.
- Timeouts and `GitFailed` records saved by older versions are not converted. Inspect those deliveries before upgrading.

[#26](https://github.com/favouradesiyan/openhands-factory/issues/26) stays open and unattended
publication stays blocked: production operation stays paused and this change does not complete #26. Worker shutdown proof, Docker teardown and live handoff acceptance are
outside this change. These host Git checks preserve delivery identity, artifacts and publication
ownership evidence. They require an operator to confirm shutdown and cover only part of the work
that unsupported local executors can leave running.

## Test scope

`tests/test_git_drain.py` uses real Git and SQLite, fake agents and no credentials. A real clean
filter outlives its timed-out Git parent; injected timeouts cover the remaining state edges. Another
control kills only the real Git verifying a prepared checkout and shows that its live filter writes to
the abandoned directory, not the installed checkout. An injected signal failure covers the recorded
path for zero-budget and enrolled deliveries.
`tests/test_post_author_drain.py` kills a real forked coordinator with SIGKILL while its Git and
filter keep running, for zero-budget, published-repair and enrolled deliveries. It also kills only the
real Git while its filter keeps running. Injected save, lease and interrupt failures cover the marker's
other transitions. Resumes after a failed opening save and after a returned Git failure are covered for
zero-budget and enrolled deliveries, and a finished author without a marker is shown to stay blocked.
`tests/test_baseline_drain.py` kills a real coordinator and then its real `git reset`, leaving only a
smudge filter alive, for zero-budget and enrolled deliveries. Injected interrupts, timeouts, save
failures and lease losses cover both baseline windows, retry and cooldown records, the retry proof, the
feedback verifier, a manual job, atomic blocking and historical reconciliation after SQLite reopen.
`tests/test_checkout_install_drain.py` kills the coordinator and Git during each marked
verification, leaving a real filter alive. Credential-free controls cover auth evidence,
refresh, rename ordering, GitLab source receipts and failure handling.
`tests/test_source_process.py` kills the coordinator or Git during the plan reviewer and implementer
source checks with fake GitHub and GitLab adapters. The Git-only cases roll back recording.
A deliberate assertion exercises bounded cleanup. The source and recorder tests compare fresh
SQLite reads across interruptions, lost acknowledgements, base movement and retries.
These credential-free tests do not establish live provider or remote safety.
`tests/test_signal_drain.py` kills a real Git with SIGKILL while its clean filter keeps running, for
`tick` on a published repair and `submit` on an enrolled delivery. No successor runs while the filter is
alive; after an attested drain, one continuation runs with no agent replay or extra budget use. Injected
`-9` exits cover the other unmarked boundaries, including the feedback verifier and a GitLab repair on
fake adapters. Failed marker saves are read back through a new connection. Tests named `known_limitation`
assert the unsafe retry after a rollback or failed ownership read; they do not show that it is safe.
`tests/test_gate_drain.py` interrupts all eight gate positions, breaks the opening and clearing saves and
compares fresh SQLite reads through one drain and one continuation. It also covers changed verifier
evidence, uncertain repair admission, dry-run and a moved Autofix base. These are injected faults: no
live helper runs in a publication gate there.
`tests/test_gate_process.py` uses real Git and a surviving filter at final review, the push guard and
feedback entry. It kills the coordinator or Git, verifies that the successor refuses while the filter
is alive without running checkout Git, and preserves late output before an attested continuation. The fixture verifies process and
group exit before reconciliation. These controlled test cleanups do not supply automatic runtime shutdown.
None of these files exercises a live provider, tracker or Docker runtime.
