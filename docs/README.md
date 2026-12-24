# Documentation

[Project overview](../README.md)

## Use and operate

1. [Usage](usage.md): pinned install (no clone), OpenHands plugin use, first dry-run, supervised publication, separate work/personal setups.
2. [Configuration](configuration.md): all TOML fields and validated examples.
3. [Models](model-matrix.md): role choices, independence, automatic fallback and identity.
4. [Troubleshooting](troubleshooting.md): readiness, block codes and safe recovery.
5. [Security](security.md): credentials, trusted host and remaining isolation boundary.

## Workflows

- [Delivery contracts](delivery.md): GitHub/GitLab issue admission, review and publication.
- [Features and Jira](features.md): approved dependency graphs, parallel work and intake.
- [Dashboard](dashboard.md): read-only run state, logs and navigation.
- [OpenHands Automations](automation.md): dry-run trigger over the installed coordinator: pinned packaging and schedules.
- [Station interoperability](interop.md): triage, reviewer and watchdog boundaries.
- [Smoke procedure](smoke-procedure.md): live provider and disposable tracker acceptance.

## Develop

- [Architecture](architecture.md) and [contributing](contributing.md).
- [Fallback SDK integration](fallback-sdk-prerequisites.md).
- [SDK archive lifecycle (1.69.0 / 1.71.1)](sdk-169-archive-lifecycle.md) explains why worker handoff remains blocked.
- [Writer handoff guard](writer-handoff-plan.md): when a delivery waits for an attested drain, and what remains under #26.
- [Local Git timeout recovery](git-drain-plan.md): why a timed-out or signal-killed Git command, or a coordinator killed during stage-baseline Git, post-author Git or receipt-backed checkout verification, also waits for a drain, and its limits.
- [Factory improvement roadmap and research](factory-improvement.md).
- [Astra 6.3 audit and prioritized follow-ups](reviews/2026-12-12-astra-audit.md).
- Design history: [delivery handoff](openhands-handoff.md), [GitLab](gitlab-plan.md),
  [features](feature-plan.md), [Autofix](autofix-plan.md), [feedback](feedback-plan.md),
  [Automation](automation-plan.md), [Jira](jira-intake-plan.md),
  [dashboard navigation](dashboard-navigation-plan.md), [Autofix repair](issue-29-repair-plan.md).

Design plans preserve decisions and deferred work; the operator guides and current
schema describe what is available now.

For tracked work on this repository, see [supervised self-development](self-development.md).
