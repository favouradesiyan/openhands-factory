# Release plan

[Contributing](contributing.md) · [Security](security.md) · [Roadmap issue #1](https://github.com/favouradesiyan/openhands-factory/issues/1)

This is the proposed procedure for [issue #21](https://github.com/favouradesiyan/openhands-factory/issues/21),
not an installed release workflow. The first public version will be **0.0.1**.
The current `0.1.0` declarations in `pyproject.toml` and `src/oh_factory/__init__.py` are provisional.
No release PR, tag, GitHub Release or package-registry publication is enabled by this document.

## Readiness before setup

A maintainer must record completion evidence for #1, #7, #8, #9, #12, #14, #15, #16 and all remaining
implementation work, including #26 recovery. Closed issues still need their applicable live acceptance
checks. Missing evidence keeps release automation absent or disabled. Passing fixture tests alone does
not establish live provider, private-checkout, fresh-machine or safe worker-shutdown acceptance.

Reuse the upstream [Release Please Action](https://github.com/googleapis/release-please-action) and its
Python strategy. Pin the Action to a verified immutable release commit at implementation time. Do not
add a custom version calculator, changelog generator, publisher or scheduler. OpenHands coordinates
development; Release Please owns release bookkeeping.

## First version and later versions

Start the root manifest empty (`{}`), with a root Python package configuration and an explicit
`release-as: 0.0.1` override. Use component-free, v-prefixed tags and root `CHANGELOG.md`. Verify the
pinned Python strategy updates **both** version declarations; use its extra-file updater if needed.
Do not seed the manifest at 0.0.1 and assume the next release will also be 0.0.1: the manifest represents
the current/previous version. The override must be removed after the first release.
[Manifest configuration](https://github.com/googleapis/release-please/blob/main/docs/manifest-releaser.md)
documents these controls.

After publishing v0.0.1, keep both Prepare and Publish idle until a separately reviewed cleanup PR
removing the override has merged. Choose normal SemVer behavior, explicitly disabling both pre-major bump exceptions:
from 0.0.1, an isolated `fix` proposes 0.0.2, `feat` proposes 0.1.0, and a breaking change proposes 1.0.0.
Keep commits and squash titles Conventional Commit compliant. Verify this policy against the selected
pin rather than assuming its defaults.

## Supervised workflow

Use maintainer-only manual dispatch for both modes, with no push trigger and no automatic merge:

| Mode | Upstream inputs | Result |
| --- | --- | --- |
| Prepare | `skip-github-release: true`, `skip-github-pull-request: false` | Reviewable version/changelog PR only |
| Publish | `skip-github-pull-request: true`, `skip-github-release: false` | Tag and GitHub Release for the approved merged release PR |

Both jobs must accept only `refs/heads/main`. Use one workflow concurrency group for both modes with
`cancel-in-progress: false`. **Both credential-bearing environments** must also restrict deployments to
main through GitHub's native environment settings. A workflow-level condition alone is insufficient:
another branch can change its workflow. Require a maintainer reviewer and prevent self-review for the
publish environment. Keep the entire workflow, including Prepare, disabled until both native main-only
restrictions have been verified against a non-main workflow with its ref condition removed. Leave it
disabled if either restriction cannot be enforced or verified.
Publish must also remain disabled if per-run maintainer approval or prevention of self-review cannot
be enforced.

The maintainer verifies the selected Action pin and reviews the complete release PR diff at its latest
head, the complete readiness record, both version updates and the changelog. Require the repository
check and both Linux/macOS test jobs to pass on that exact
head, including after a bot update. Use native required checks and reviews where available; recheck
all three passing checks and approvals immediately before merging. A changed head invalidates the earlier
approval. Merge with the provider's expected-head condition, such as `gh pr merge --match-head-commit`,
and record the resulting merge SHA.
Merging does not publish; the maintainer subsequently dispatches Publish on main.

Before granting that run access to its environment secret, its reviewer must confirm exactly one
eligible merged release PR, matching the recorded PR number, merge SHA, version/tag and green reviewed
head. Check the trusted workflow and readiness evidence again, and confirm no other Prepare, merge or
Publish operation is underway; workflow concurrency does not serialize manual merges. Reject stale queued runs whose candidate
no longer matches. Do not prepare or merge another release while publication or first-version cleanup
is outstanding. This is a supervised, serialized procedure, not unattended release automation.

The pinned Action must select the merged release PR's commit even if an unrelated main commit follows.
Verify its candidate enumeration before activation. Retry a failed publication only after checking any
existing tag/release against the recorded merge result, using the same upstream Publish mode. Never
automatically delete or move an existing public tag. If the pin and native controls cannot support the
single-candidate procedure, leave Publish disabled rather than adding a custom publisher.

## Credentials and CI

For the first implementation, use a maintainer-provisioned, repository-scoped, expiring fine-grained PAT
stored in each job's protected environment, with Contents, Pull requests and Issues write grants as
required by the upstream Action. Satisfy any repository/organization approval and SSO requirements.
The publish credential becomes available only after that run's approval. Workflow `GITHUB_TOKEN`
permissions remain read-only; it is not an Action-token fallback. Missing credentials must stop before
the Action runs, and denied authorization must stop it. No desktop credential export or Workflows write
permission is needed. A future App migration needs supported per-run installation-token minting.

The explicit token is needed so generated or updated release PRs trigger CI; events created using the
repository `GITHUB_TOKEN` ordinarily do not start another workflow. The Action's
[token guidance](https://github.com/googleapis/release-please-action#github-credentials) explains this
limitation. Existing CI path filters include both version files. A missing CI run is a failed acceptance
check, not a green empty status list. Manual maintainer dispatch starts Publish without relying on a bot
push event. Keep token grants distinct from the workflow's own
[GITHUB_TOKEN permissions](https://docs.github.com/en/actions/tutorials/authenticate-with-github_token).

## Evidence required before activation

- Validate the manifest and Action pin. With no existing tags, an empty manifest, provisional 0.1.0
  declarations and fix/feat/breaking history, an isolated upstream fixture must propose exactly 0.0.1,
  set the generated root manifest entry to 0.0.1, update both declarations and root changelog, and
  select tag v0.0.1.
- From the resulting first-release manifest/tag state, remove the override and verify the three later
  version examples above. An ordinary main push during cleanup must trigger no release work.
- Verify Prepare cannot publish, no automatic merge or registry steps exist, and non-main dispatches
  cannot obtain either secret even if their workflow removes its ref condition.
- Verify candidate selection, tag target and recovery for unrelated main commits, premature merges,
  stale/duplicate dispatches, competing eligible PRs and partial tag/release creation. Unclear candidate
  identity must prevent environment approval and credential access.
- Change a release PR head after approval and verify the stale approval cannot authorize its merge.
- Observe real CI on release PR creation and a subsequent bot update; independently review the final
  workflow/configuration/docs and the exact release PR head before merging.

These checks have **not** been completed by writing this plan. The implementation must extend
[contributing](contributing.md), [security](security.md) and [troubleshooting](troubleshooting.md) with the
actual setup, secret rotation, approval, validation and failure-recovery steps. Package-registry
publication requires a separate explicit scope and configuration.
