"""Pinned OpenHands check-selection helpers; see NOTICE.md (MIT)."""

NON_BLOCKING_CHECK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
AWAITING_APPROVAL_CONCLUSION = "action_required"
AWAITING_APPROVAL_NOTE = " (awaiting maintainer approval)"


class ReviewChecks:
    @staticmethod
    def _check_app_identity(run):
        """The app that reported a check run, as a stable grouping key."""
        app = run.get("app") or {}
        if isinstance(app, dict):
            return str(app.get("slug") or app.get("id") or app.get("name") or "")
        return str(app)

    @staticmethod
    def _check_run_order(run):
        """Deterministic ordering by run ID, then start time as a tie-break.

        The check-run ID is a monotonically increasing per-repository counter,
        so it tracks creation order even when `started_at` is absent, and it is
        the primary key. Ordering by start time first broke in both directions:
        a missing start time sorted before every real timestamp (an older queued
        run lost to an earlier success), and the earlier `~{run_id}` fallback
        sorted after every real timestamp (an older queued run outranked a newer
        success). The start time only breaks a tie when two runs share an ID or
        have none.
        """
        run_id = int(run.get("id") or 0)
        return (run_id, run.get("started_at") or "")

    @staticmethod
    def _workflow_run_order(run):
        """Deterministic ordering for workflow runs, keyed by run ID first.

        Workflow-run IDs are the same monotonic per-repository counter as
        check-run IDs, so the ID is again the primary key. The start time lives
        in `run_started_at` (`created_at` before the run starts) and only breaks
        a tie.
        """
        run_id = int(run.get("id") or 0)
        return (run_id, run.get("run_started_at") or run.get("created_at") or "")

    @staticmethod
    def _latest_by_group(runs, sha, order, group):
        """Keep the latest run per group, ignoring any other head's runs.

        GitHub lists every run for a commit, so a check that was re-run after a
        fix would otherwise contribute its superseded failure forever. Only runs
        attributed to the exact head count: a run left behind on an obsolete head
        must not block the push that fixed it. Within a group the latest run
        wins, ordered by the run ID (the reliable creation sequence) with the
        start time as a tie-break, so a newer queued or in-progress re-run
        supersedes an earlier success and makes the head wait even when its start
        time is still absent, while an older run without a start time cannot
        outrank a newer success.
        """
        latest = {}
        for run in runs:
            if run.get("head_sha") != sha:
                continue
            key = group(run)
            current = latest.get(key)
            if current is None or order(run) > order(current):
                latest[key] = run
        return list(latest.values())

    def _latest_check_runs(self, sha, check_runs):
        """Return only the latest run of each logical check on the exact head.

        A logical check is its name plus the reporting app identity, so two apps
        that use the same name stay independent.
        """
        return self._latest_by_group(
            check_runs,
            sha,
            self._check_run_order,
            lambda run: (
                run.get("name") or "unnamed check",
                self._check_app_identity(run),
            ),
        )

    @staticmethod
    def _classify_runs(reporters):
        """Split runs into blocking, pending, and green by status/conclusion.

        A completed run whose conclusion is neither blocking nor explicitly
        non-blocking fails closed, so an unknown conclusion cannot silently
        approve a PR. A run that has not completed, or one awaiting a
        maintainer's approval to run, means waiting, never approval.
        """
        blocking, pending = [], []
        for run in reporters:
            name = run.get("name") or "unnamed check"
            status = (run.get("status") or "").lower()
            conclusion = (run.get("conclusion") or "").lower()
            if status != "completed":
                pending.append(name)
            elif conclusion == AWAITING_APPROVAL_CONCLUSION:
                pending.append(f"{name}{AWAITING_APPROVAL_NOTE}")
            elif conclusion in NON_BLOCKING_CHECK_CONCLUSIONS:
                continue
            else:
                blocking.append(name)
        if blocking:
            return "blocked", sorted(set(blocking))
        if pending:
            return "waiting", sorted(set(pending))
        return "green", []


class DeliveryWatchdog:
    def ci_passed(self, sha):
        """Actions read works with fine-grained PATs; permission errors fail closed."""
        runs = {}
        for page in range(1, 11):
            result = self.gh(
                "GET", f"/actions/runs?head_sha={sha}&per_page=100&page={page}"
            )
            for run in result["workflow_runs"]:
                if run["head_sha"] != sha:
                    return False
                runs[run["id"]] = run
            if len(result["workflow_runs"]) < 100:
                if result["total_count"] != len(runs):
                    return False
                latest = {}
                for run in sorted(
                    runs.values(), key=lambda r: r["run_number"], reverse=True
                ):
                    # A newer execution supersedes the same workflow trigger,
                    # but a passing push must not hide a failing PR workflow.
                    latest.setdefault(
                        (run["workflow_id"], run["event"], run["head_branch"]), run
                    )
                return set(self.config.get("required_workflow_ids", [])) <= {
                    r["workflow_id"] for r in latest.values()
                } and all(
                    r["status"] == "completed" and r["conclusion"] == "success"
                    for r in latest.values()
                )
        return False
