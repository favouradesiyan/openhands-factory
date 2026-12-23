"""``oh-factory`` command line: validate, doctor, smoke, status."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

from .auth import check_profile
from .config import AcpProfile, load_config
from .coordinator import Coordinator
from .errors import ConfigError, FactoryError, StageBlocked, StateReconciliationError
from .state import StateStore


def _cmd_validate(args) -> int:
    cfg = load_config(args.config)
    print(f"OK: {len(cfg.profiles)} profiles, {len(cfg.projects)} projects")
    for name, p in cfg.profiles.items():
        detail = p.provider if isinstance(p, AcpProfile) else p.model
        print(f"  profile {name}: {p.kind} ({detail})")
    for pname, project in cfg.projects.items():
        for role, a in project.roles.items():
            model = f" model={a.model}" if a.model else ""
            print(f"  {pname}.{role} -> {a.profile}{model}")
    return 0


def _cmd_doctor(args) -> int:
    cfg = load_config(args.config)
    if args.project is not None and args.project not in cfg.projects:
        raise ConfigError(
            f"unknown project {args.project!r}; configured: {', '.join(cfg.projects)}"
        )
    store = StateStore(cfg.state_db)
    bad = 0
    try:
        for pname, project in cfg.projects.items():
            if args.project not in (None, pname):
                continue
            for role, assignment in project.roles.items():
                ready = False
                chain = cfg.profile_chain(assignment.profile, assignment.fallback)
                print(f"{pname}.{role}: {' -> '.join(chain)}")
                for name in chain:
                    try:
                        circuit = store.circuit(name)
                        if circuit:
                            raise StageBlocked(f"unavailable until {circuit['unavailable_until']}: {circuit['reason']}")
                        check_profile(name, cfg.profiles[name])
                        ready = True
                        print(f"ready    {name}")
                    except StageBlocked as exc:
                        print(f"BLOCKED  {name}: {exc}")
                if not ready:
                    bad += 1
    finally:
        store.close()
    return 1 if bad else 0


def _cmd_smoke(args) -> int:
    cfg = load_config(args.config)
    store = StateStore(args.state_db or cfg.state_db)
    try:
        rows = Coordinator(cfg, store).run_job(args.project, args.job_id, args.task)
        for r in rows:
            print(f"{r.stage:<12} {r.status:<10} profile={r.profile} conversation={r.conversation_id}")
            if r.error_code:
                print(f"  [{r.error_code}] {r.error}")
        state = store.manual(args.job_id)
        if state and state["operation"]:
            raise StageBlocked("unsettled manual writer", "WorkspaceDrainRequired")
        return 0 if rows and all(r.status == "completed" for r in rows) else 2
    except (StageBlocked, StateReconciliationError) as exc:
        state = store.manual(args.job_id)
        if getattr(exc, "code", None) != "WorkspaceDrainRequired" and not (state and state["operation"]):
            raise
        job = getattr(exc, "manual_job", args.job_id)
        project = store.job(job)["project"]
        command = ["oh-factory", "reconcile-interrupted", "-c", args.config, "--project", project,
                   "--job-id", job, "--state-db", store.path, "--plan"]
        print(f"[WorkspaceDrainRequired] {exc}. After drain run {shlex.join(command)}", file=sys.stderr)
        return 2
    finally:
        store.close()


def _cmd_reconcile(args):
    from .delivery import Delivery
    cfg = load_config(args.config)
    store = StateStore(args.state_db or cfg.state_db)
    try:
        try:
            manifest = json.loads(Path(args.manifest).read_text()) if args.manifest else None
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read reconciliation manifest: {exc}") from exc
        if args.manifest and not isinstance(manifest, dict):
            raise ConfigError("reconciliation manifest must be an object")
        if store.job(args.job_id) and store.is_manual(args.job_id):
            from .manual import reconcile
            result = reconcile(cfg, store, args.project, args.job_id, manifest, retire=args.retire,
                               manifest_path=args.manifest)
        else:
            if args.retire:
                raise ConfigError("--retire is only available for a manual --plan")
            result = Delivery(Coordinator(cfg, store), args.project).reconcile_interrupted(args.job_id, manifest)
        print(json.dumps(result, indent=2))
    finally:
        store.close()
    return 0


def _cmd_retry(args):
    from .delivery import Delivery
    cfg = load_config(args.config)
    store = StateStore(args.state_db or cfg.state_db)
    try:
        try:
            manifest = json.loads(Path(args.manifest).read_text()) if args.manifest else None
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read retry manifest: {exc}") from exc
        if args.manifest and not isinstance(manifest, dict):
            raise ConfigError("retry manifest must be an object")
        result = Delivery(Coordinator(cfg, store), args.project).retry(args.issue, manifest)
        if result is None:
            print("Delivery capacity or checkout is busy; retry after the current owner finishes.")
            return 2
        print(json.dumps(result, indent=2))
        return 2 if result.get("status") == "blocked" else 0
    finally:
        store.close()


def _cmd_reconcile_review(args):
    from .delivery import Delivery
    cfg = load_config(args.config)
    store = StateStore(args.state_db or cfg.state_db)
    try:
        try:
            manifest = json.loads(Path(args.manifest).read_text()) if args.manifest else None
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read review recovery manifest: {exc}") from exc
        if args.manifest and not isinstance(manifest, dict):
            raise ConfigError("review recovery manifest must be an object")
        result = Delivery(Coordinator(cfg, store), args.project).reconcile_review(args.issue, args.stage, manifest)
        print(json.dumps(result, indent=2))
        return 0
    finally:
        store.close()


def _cmd_status(args) -> int:
    cfg = load_config(args.config)
    store = StateStore(args.state_db or cfg.state_db)
    rows = store.stages(args.job_id)
    delivery = store.delivery(args.job_id)
    manual = store.manual(args.job_id)
    if manual:
        if manual["retired"]:
            print("manual job permanently retired")
        elif manual["operation"]:
            print("[WorkspaceDrainRequired] unresolved manual attempt")
        elif manual["receipt"]:
            print(f"manual resume receipt {manual['receipt']['id']} awaiting next attempt")
    if delivery:
        print(f"delivery {delivery['status']} branch={delivery['branch']}"
              f" reviewed_sha={delivery.get('reviewed_sha')} draft={delivery.get('draft_url')}")
        from .review_progress import progress
        if summary := progress(delivery):
            from .redaction import outbound_redactor
            redactor = outbound_redactor(store.db.execute("SELECT length,digest FROM prompt_redactions"))
            print("review_progress " + json.dumps(redactor.clean(summary, redact_keys=False)))
        if delivery.get("error"):
            print(f"[{delivery['error_code']}] {delivery['error']}")
    for r in rows:
        print(f"{r.stage:<12} {r.status:<10} attempts={r.attempts} profile={r.profile}"
              f" model={r.model} requested={r.configured_profile}/{r.configured_model}"
              f" conversation={r.conversation_id} evidence={r.evidence_id}")
        if r.fallback_reason:
            print(f"  fallback: {r.fallback_reason}")
        for attempt in store.attempt_log(args.job_id, r.stage):
            if attempt["outcome"] in ("fallback", "retry", "circuit"):
                print(f"  {attempt['outcome']}: {attempt['detail']}")
    for circuit in store.circuits():
        print(f"circuit {circuit['profile']} unavailable_until={circuit['unavailable_until']} {circuit['reason']}")
    store.close()
    return 0 if rows or delivery else 1


def _cmd_delivery(args) -> int:
    cfg = load_config(args.config)
    store = StateStore(args.state_db or cfg.state_db)
    try:
        coordinator = Coordinator(cfg, store)
        result = (coordinator.submit(args.project, args.issue) if args.cmd == "submit"
                  else coordinator.tick(args.project))
        if result is None:
            print("No eligible unclaimed issue")
            return 0
        print(f"{result['job_id']} {result['status']}")
        if result.get("draft_url"):
            print(result["draft_url"])
        if result.get("error"):
            print(f"[{result['error_code']}] {result['error']}")
        return 2 if result["status"] == "blocked" else 0
    finally:
        store.close()


def _cmd_serve(args) -> int:
    from .dashboard import Dashboard, make_server
    cfg = load_config(args.config)
    dashboard = Dashboard(cfg, args.state_db or cfg.state_db, args.stale_after)
    server = make_server(dashboard, args.host, args.port, args.allow_remote,
                         not args.no_notifications)
    address = server.server_address
    host = f"[{address[0]}]" if ':' in address[0] else address[0]
    print(f"Factory dashboard: http://{host}:{address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _cmd_archive(args) -> int:
    from .run_archive import archive_run
    cfg = load_config(args.config)
    archive_run(args.state_db or cfg.state_db, args.job_id, args.resolved_by, args.reason)
    print(f"Archived {args.job_id} in dashboard history; execution evidence is unchanged.")
    return 0


def _cmd_feature(args) -> int:
    from .feature import FeatureFactory
    cfg = load_config(args.config)
    store = StateStore(args.state_db or cfg.state_db)
    try:
        factory = FeatureFactory(Coordinator(cfg, store))
        if args.cmd == "feature-import":
            try:
                raw = json.loads(Path(args.spec).read_text())
            except (OSError, ValueError) as exc:
                raise ConfigError(f"cannot read feature spec: {exc}") from exc
            result = factory.import_spec(args.feature_id, raw)
        elif args.cmd == "feature-reconcile-mirror":
            result = factory.reconcile_mirror(args.feature_id, args.task, args.token,
                                              confirmed_unsent=args.confirmed_unsent)
        elif args.cmd == "feature-tick":
            result = factory.tick(args.feature_id)
        else:
            result = store.feature(args.feature_id)
            if result is None:
                raise ConfigError(f"unknown feature {args.feature_id!r}")
            source = result["spec"].get("jira")
            if source and (receipt := store.jira_receipt(source["site"], source["root_id"])):
                result["jira_receipt"] = {k: receipt[k] for k in ("status", "outcome", "updated_at")}
        print(json.dumps(result, indent=2))
        return 2 if result["status"] == "blocked" else 0
    finally:
        store.close()


def _cmd_autofix(args) -> int:
    from .autofix import AutofixFactory
    cfg = load_config(args.config)
    store = StateStore(args.state_db or cfg.state_db)
    try:
        if args.cmd == "finding-status":
            if args.project not in cfg.projects:
                raise ConfigError(f"unknown project {args.project!r}")
            if args.finding:
                result = store.finding(args.finding)
                if result is None or result["project"] != args.project:
                    raise ConfigError("unknown finding for this project")
            else:
                result = store.findings(args.project)
        else:
            factory = AutofixFactory(Coordinator(cfg, store), args.project)
            if args.cmd == "finding-reconcile-promotion":
                result = factory.reconcile_promotion(args.finding, args.token,
                                                     confirmed_unsent=args.confirmed_unsent)
            else:
                result = factory.discover() if args.cmd == "discover" else factory.promote(args.finding, args.issue)
        print(json.dumps(result, indent=2))
        return 2 if isinstance(result, dict) and result.get("status") == "blocked" else 0
    finally:
        store.close()


def _cmd_jira(args) -> int:
    from .feature import FeatureFactory
    from .jira import JiraIntake

    cfg = load_config(args.config)
    if args.site is not None and args.site not in cfg.jira:
        raise ConfigError("unknown configured Jira site")
    store = StateStore(args.state_db or cfg.state_db)
    try:
        factory = FeatureFactory(Coordinator(cfg, store))
        if args.cmd == "jira-import":
            result = JiraIntake(factory, cfg.jira[args.site]).submit(args.key)
            print(json.dumps({"key": args.key, "feature_id": result["feature_id"], "status": result["status"]}))
            return 2 if result["status"] == "blocked" else 0
        selected = ([args.site] if args.site is not None
                    else [name for name, site in cfg.jira.items() if site.enabled])
        results = {}
        for name in selected:
            try:
                results[name] = JiraIntake(factory, cfg.jira[name]).poll()
            except StageBlocked as exc:
                results[name] = [{"error_code": exc.code, "error": str(exc)}]
        print(json.dumps(results, indent=2))
        return 2 if any(item.get("error_code") or item.get("status") == "blocked"
                        for items in results.values() for item in items) else 0
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oh-factory")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("-c", "--config", required=True)
        sp.set_defaults(fn=fn)
        return sp

    add("validate", _cmd_validate, "validate the configuration (no credentials needed)")
    sp = add("doctor", _cmd_doctor, "check sign-ins/keys for the profiles in use")
    sp.add_argument("--project")
    sp = add("smoke", _cmd_smoke, "run one manual job through the configured roles")
    sp.add_argument("--project", required=True)
    sp.add_argument("--job-id", required=True)
    sp.add_argument("--task", required=True)
    sp.add_argument("--state-db")
    sp = add("status", _cmd_status, "show persisted stage state for a job")
    sp.add_argument("--job-id", required=True)
    sp.add_argument("--state-db")

    sp = add("serve", _cmd_serve, "serve the local read-only run dashboard")
    sp.add_argument("--state-db")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8080)
    sp.add_argument("--allow-remote", action="store_true")
    sp.add_argument("--stale-after", type=float, default=900, metavar="SECONDS")
    sp.add_argument("--no-notifications", action="store_true")

    sp = add("reconcile-interrupted", _cmd_reconcile, "reconcile explicitly drained delivery or manual work")
    sp.add_argument("--retire", action="store_true", help="plan permanent manual retirement after drain")
    sp.add_argument("--state-db")
    sp.add_argument("--project", required=True)
    sp.add_argument("--job-id", required=True)
    mode = sp.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--manifest")

    sp = add("reconcile-review", _cmd_reconcile_review, "retire one explicitly inspected unusable initial review")
    sp.add_argument("--state-db")
    sp.add_argument("--project", required=True)
    sp.add_argument("--issue", required=True, type=int)
    sp.add_argument("--stage", required=True, choices=("plan_reviewer", "diff_reviewer"))
    mode = sp.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--manifest")

    sp = add("retry", _cmd_retry, "authorize a bounded re-plan after issue requirements change")
    sp.add_argument("--state-db")
    sp.add_argument("--project", required=True)
    sp.add_argument("--issue", required=True, type=int)
    mode = sp.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--manifest")

    sp = add("archive-run", _cmd_archive, "move an idle run to dashboard history without changing its result")
    sp.add_argument("--state-db")
    sp.add_argument("--job-id", required=True)
    sp.add_argument("--resolved-by", required=True, help="HTTPS link to the replacement work")
    sp.add_argument("--reason", required=True)

    for name in ("tick", "submit"):
        sp = add(name, _cmd_delivery, "deliver one admitted SCM issue")
        sp.add_argument("--project", required=True)
        sp.add_argument("--state-db")
        if name == "submit":
            sp.add_argument("--issue", required=True, type=int)

    for name in ("feature-import", "feature-tick", "feature-status", "feature-reconcile-mirror"):
        sp = add(name, _cmd_feature, "import, advance or inspect a persistent feature graph")
        sp.add_argument("--feature-id", required=True)
        sp.add_argument("--state-db")
        if name == "feature-import":
            sp.add_argument("--spec", required=True)

        if name == "feature-reconcile-mirror":
            sp.add_argument("--task", required=True, help="task key, or @parent")
            sp.add_argument("--token", required=True)
            sp.add_argument("--confirmed-unsent", required=True, metavar="INCIDENT")

    for name in ("jira-import", "jira-poll"):
        sp = add(name, _cmd_jira, "verify and import Jira stories or epics")
        sp.add_argument("--site", required=name == "jira-import")
        sp.add_argument("--state-db")
        if name == "jira-import":
            sp.add_argument("--key", required=True)

    for name, help_text in (
        ("discover", "run one bounded functional defect scan"),
        ("finding-status", "inspect findings stored for a project"),
        ("finding-promote", "attach a verified finding to a tracker issue"),
        ("finding-reconcile-promotion", "reconcile an uncertain tracker issue creation"),
    ):
        sp = add(name, _cmd_autofix, help_text)
        sp.add_argument("--project", required=True)
        sp.add_argument("--state-db")
        if name != "discover":
            sp.add_argument("--finding", required=name != "finding-status")
        if name == "finding-promote":
            sp.add_argument("--issue", type=int)
        if name == "finding-reconcile-promotion":
            sp.add_argument("--token", required=True)
            sp.add_argument("--confirmed-unsent", required=True, metavar="INCIDENT")

    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except FactoryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
