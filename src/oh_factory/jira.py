"""Verify Jira Cloud hierarchy and hand it to the existing Feature coordinator."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from http.client import HTTPException
from contextlib import contextmanager
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ._vendor.jira import comment_payload, extract_adf_text, parse_timestamp, ready_search
from .config import JIRA_ID, JIRA_PROJECT
from .errors import StageBlocked
from .feature import FeatureSpec


KEY = r"[A-Z][A-Z0-9_]{0,63}-[1-9][0-9]{0,19}"
PAGE_LIMIT = 1000
STICKY = {
    "RequirementsChanged", "RepoMappingMissing", "RepoMappingAmbiguous",
    "DestinationUnsupported", "ApprovalPolicyChanged", "FeatureConflict",
    "AmbiguousDependency", "DependencyCycle", "InvalidSpec",
}


def incomplete(message):
    return StageBlocked(message, "HierarchyIncomplete")


def issue_id(value):
    if type(value) not in (str, int) or not re.fullmatch(JIRA_ID, str(value)):
        raise ValueError
    return str(value)


def verify_child_ids(root_id, expected, observed):
    if len(set(expected)) != len(expected) or len(set(observed)) != len(observed):
        raise incomplete(f"duplicate Jira child identity under {root_id}")
    if set(expected) != set(observed):
        missing = sorted(set(expected) - set(observed))
        extra = sorted(set(observed) - set(expected))
        raise incomplete(f"Jira children disagree for {root_id} (missing {missing[:10]}, extra {extra[:10]})")


def resolve_route(routes, item):
    project = item["project"]
    matches = {routes[(project, c)] for c in item["components"] if (project, c) in routes}
    if not matches and (project, None) in routes:
        matches.add(routes[(project, None)])
    if not matches:
        raise StageBlocked(f"no Jira repository mapping for {item['id']} in {project}", "RepoMappingMissing")
    if len(matches) != 1:
        raise StageBlocked(f"multiple Jira repository mappings for {item['id']} in {project}",
                           "RepoMappingAmbiguous")
    return matches.pop()


def target(factory, name):
    p = factory._project(name)
    if p.scm == "gitlab":
        destination = factory.c.scm(name).canonical_repo
        mapped, _ = factory._mapped(destination, "gitlab")
        if mapped != name:
            raise StageBlocked(f"GitLab repository for {name} has multiple delivery mappings",
                               "RepoMappingAmbiguous")
        return [name, p.scm, p.repo, p.base_branch, destination]
    peers = [n for n, cfg in factory.c.config.projects.items()
             if cfg.scm == "github" and cfg.repo.lower() == p.repo.lower()]
    if len(peers) != 1:
        raise StageBlocked(f"GitHub repository for {name} has multiple delivery mappings", "RepoMappingAmbiguous")
    return [name, p.scm, p.repo, p.base_branch]


def validate_saved_route(factory, data):
    source = data["spec"]["jira"]
    configured_origin = source.get("configured_origin")
    if configured_origin:
        site = next((s for s in factory.c.config.jira.values() if s.origin == configured_origin), None)
        if not site or not site.enabled:
            raise StageBlocked("enable the verified Jira site before resuming its feature", "JiraSiteDisabled")
        for item in source["routing"]:
            name = resolve_route(site.route_map, item)
            if name != source["targets"][item["id"]][0]:
                raise StageBlocked("Jira repository mapping changed; reconcile the saved graph", "RequirementsChanged")
        if site_contract(site) != source["site_contract"]:
            raise StageBlocked("Jira hierarchy or reader configuration changed; reconcile the saved graph",
                               "RequirementsChanged")
    for expected in source["targets"].values():
        if target(factory, expected[0]) != expected:
            raise StageBlocked("Jira repository or base changed; reconcile the saved graph", "RequirementsChanged")
    if factory._project(data["spec"]["project"]).feature.approval != "parent-label":
        raise StageBlocked("Jira root approval policy changed; restore parent-label and reconcile",
                           "ApprovalPolicyChanged")


def site_contract(site):
    return site.model_dump(include={
        "reader_account_id", "hierarchy", "closing_read", "ready_label", "epic_type_id", "story_type_id",
        "subtask_type_id", "acceptance_field", "dependency_links",
    })


def _feature_id(site, root_id):
    digest = hashlib.sha256(site.encode()).hexdigest()
    return f"jira:{digest}:{root_id}"


def _source_owners(store, site, ids):
    return {row["feature_id"] for sid in ids if (row := store.jira_source(site, sid))}


@contextmanager
def _claim_guards(store, site, root_id, ids):
    fid = _feature_id(site, root_id)
    identities = [f"jira:{site}#{sid}" for sid in ids]
    while True:
        owners = _source_owners(store, site, ids) | {fid}
        with store.write_guards(owners, identities):
            if _source_owners(store, site, ids) <= owners:
                yield
                return


def _block_owned(store, site, ids, exc):
    if exc.code in STICKY or exc.code == "HierarchyIncomplete":
        owners = _source_owners(store, site, ids)
        if owners:
            store.block_jira(owners, exc.code, str(exc))


def _import_normalized(factory, source, manifest, observed_seq, display_keys):
    store = factory.store
    site, root_id, task_ids = source["site"], issue_id(source["root_id"]), source["task_ids"]
    fid = _feature_id(site, root_id)
    ids = {issue_id(sid): key for key, sid in task_ids.items()}
    if len(ids) != len(task_ids):
        raise incomplete("Jira tasks have duplicate source identities")
    ids.setdefault(root_id, None)
    with _claim_guards(store, site, root_id, ids):
        conflict = None
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            current = _source_owners(store, site, ids)
            if current - {fid}:
                conflict = StageBlocked("Jira source changed owning root; reconcile the affected features",
                                        "FeatureConflict")
                store.db.executemany(
                    "UPDATE jira_sources SET block_code=?, block_reason=?, block_seq=block_seq+1"
                    " WHERE feature_id=? AND is_root=1",
                    [(conflict.code, str(conflict), owner) for owner in current],
                )
            else:
                row = store.jira_source(site, root_id)
                existing = store.feature(fid)
                if row and row["block_code"] and row["block_code"] != "HierarchyIncomplete":
                    raise StageBlocked(row["block_reason"], row["block_code"])
                if factory._project(manifest["project"]).feature.approval != "parent-label":
                    if row:
                        raise StageBlocked("Jira root approval policy changed", "ApprovalPolicyChanged")
                    raise StageBlocked("Jira root requires parent-label approval; approved-spec needs trusted "
                                       "operator approval", "ApprovalRequired")
                targets = {root_id: target(factory, manifest["project"])}
                tasks = sorted(manifest["tasks"], key=lambda item: item["key"])
                if {task["key"] for task in tasks} != set(task_ids) or any(task.get("issue") for task in tasks):
                    raise StageBlocked("invalid Jira mirror task bindings", "InvalidSpec")
                for task in tasks:
                    selected = target(factory, task["project"])
                    if task["repo"] != selected[2] or (task_ids[task["key"]] == root_id
                                                        and selected != targets[root_id]):
                        raise StageBlocked("Jira target differs from the approved mapping", "RequirementsChanged")
                    targets[task_ids[task["key"]]] = selected
                provenance = {**source, "targets": targets}
                raw = {**manifest, "jira": provenance, "tasks": tasks}
                if existing:
                    if not row or FeatureSpec.model_validate(existing["spec"]) != FeatureSpec.model_validate(raw):
                        raise StageBlocked("Jira graph requirements or targets changed; reconcile before resuming",
                                           "RequirementsChanged")
                    if row["block_code"] == "HierarchyIncomplete":
                        if row["block_seq"] != observed_seq:
                            raise incomplete("Jira hierarchy block changed during verification; retry the import")
                        store.db.execute(
                            "UPDATE jira_sources SET block_code=NULL, block_reason=NULL,"
                            " block_seq=block_seq+1, recovered_at=?"
                            " WHERE site=? AND source_id=? AND block_seq=? AND block_code='HierarchyIncomplete'",
                            (time.time(), site, root_id, observed_seq),
                        )
                else:
                    data = factory.import_spec(fid, raw, jira=True)
                    store._save_feature(fid, data)
                    store.db.executemany(
                        "INSERT INTO jira_sources(site,source_id,feature_id,task_key,is_root) VALUES (?,?,?,?,?)",
                        [(site, sid, fid, key, int(sid == root_id)) for sid, key in ids.items()],
                    )
                if not row or row["block_code"] != "HierarchyIncomplete":
                    store.db.executemany(
                        "INSERT INTO jira_keys VALUES (?,?,?) ON CONFLICT(site,issue_key)"
                        " DO UPDATE SET source_id=excluded.source_id",
                        [(site, key, sid) for key, sid in display_keys],
                    )
        if conflict:
            raise conflict
        return store.feature(fid)


def import_normalized(factory, source, manifest, *, observed_seq=None, display_keys=()):
    try:
        return _import_normalized(factory, source, manifest, observed_seq, display_keys)
    except StageBlocked as exc:
        if exc.code not in {"HierarchyIncomplete", "FeatureConflict"}:
            _block_owned(factory.store, source["site"], [source["root_id"], *source["task_ids"].values()], exc)
        raise


def _snapshot(items):
    if not items:
        raise incomplete("Jira root is missing")
    root, *children = items
    if root["parent"] is not None or root["type"] not in ("Epic", "Story"):
        raise incomplete(f"unsupported Jira root {root['id']}")
    verify_child_ids(root["id"], root["children"], [c["id"] for c in children])
    if root["id"] in root["children"] or (root["type"] == "Epic" and not children):
        raise incomplete(f"Jira Epic or Story {root['id']} has an invalid child set")
    kind = "Story" if root["type"] == "Epic" else "Subtask"
    if any(c["type"] != kind or c["parent"] != root["id"] or c["children"] for c in children):
        raise incomplete(f"unsupported Jira hierarchy under {root['id']}")
    return root, sorted(children, key=lambda item: item["id"])


def _manifest(factory, site, routes, items, configured_site):
    root, children = _snapshot(items)
    mapping = {i["id"]: target(factory, resolve_route(routes, i)) for i in [root, *children]}
    task_ids = {f"jira-{i['id']}": i["id"] for i in children or [root]}
    keys = {sid: key for key, sid in task_ids.items()}

    def ref(sid):
        if sid in keys:
            return keys[sid]
        row = factory.store.jira_source(site, sid)
        graph = factory.store.feature(row["feature_id"]) if row and row["task_key"] and row["source_id"] != root["id"] else None
        task = graph["tasks"][row["task_key"]] if graph else None
        if not task or not task.get("identity"):
            raise StageBlocked(f"Jira prerequisite {sid} has no bound delivery", "AmbiguousDependency")
        return task["identity"]

    def body(item):
        # Use the immutable Jira ID in the link so a key rename preserves replay.
        query = urlencode({"jql": f"id = {item['id']}"})
        return f"{item['body']}\n\nJira: {site}/issues/?{query}"

    source = {"site": site, "root_id": root["id"], "task_ids": task_ids}
    if configured_site:
        source.update(configured_origin=site, site_contract=site_contract(configured_site),
                      routing=[{"id": i["id"], "project": i["project"],
                                "components": sorted(set(i["components"]))} for i in [root, *children]])
    root_deps = set(root.get("deps", []))
    source["root_dependencies"] = sorted(root_deps)
    tasks = []
    for item in children or [root]:
        sid = item["id"]
        # A prerequisite child must be able to run before the other children it gates.
        deps = set(item.get("deps", [])) | (root_deps - {sid})
        tasks.append({"key": keys[sid], "project": mapping[sid][0], "repo": mapping[sid][2],
                      "title": item["title"], "body": body(item),
                      "depends_on": sorted({ref(dep) for dep in deps})})
    manifest = {"project": mapping[root["id"]][0], "title": root["title"], "body": body(root), "tasks": tasks}
    return source, manifest


_UNREAD = object()


def import_verified_snapshot(factory, *, site, routes, initial, final, post_comment=None,
                             find_comment=None, configured_site=None, observed_seq=_UNREAD):
    root_id = initial[0]["id"]
    store = factory.store
    with _claim_guards(store, site, root_id, [item["id"] for item in initial]):
        row = store.jira_source(site, root_id)
        if observed_seq is _UNREAD:
            observed_seq = row["block_seq"] if row else None
        try:
            verified = final() if callable(final) else final
            closed = _manifest(factory, site, routes, verified, configured_site)
            opened = _manifest(factory, site, routes, initial, configured_site)
            if closed != opened:
                raise StageBlocked("Jira requirements or routes changed during preflight", "RequirementsChanged")
            source, manifest = closed
        except StageBlocked as exc:
            _block_owned(store, site, [item["id"] for item in initial], exc)
            raise
        was_incomplete = row and row["block_code"] == "HierarchyIncomplete"
        graph = import_normalized(factory, source, manifest, observed_seq=observed_seq,
                                  display_keys=[(item["key"], item["id"]) for item in verified])
    if post_comment is not None and not was_incomplete:
        acknowledge(factory, source, post_comment=post_comment, find_comment=find_comment)
    return graph


def acknowledge(factory, source, *, post_comment, find_comment=None):
    fid = _feature_id(source["site"], source["root_id"])
    with factory.store.jira_receipt_guard(fid):
        _acknowledge(factory, source, post_comment, find_comment)


def _acknowledge(factory, source, post_comment, find_comment):
    store = factory.store
    site, root_id = source["site"], source["root_id"]
    fid = _feature_id(site, root_id)
    graph = store.feature(fid)
    if not graph or not factory._project(graph["spec"]["project"]).jira_comments:
        return
    token = store.claim_jira_receipt(site, root_id)
    with store.feature_guard(fid):
        receipt = store.jira_receipt(site, root_id)
        if receipt["status"] in {"sent", "suppressed"}:
            return
        row = store.jira_source(site, root_id)
        fresh = store.feature(fid)
        try:
            validate_saved_route(factory, fresh)
            allowed = (row and row["is_root"] and row["feature_id"] == fid and not row["block_code"]
                       and factory._project(fresh["spec"]["project"]).jira_comments)
        except StageBlocked:
            allowed = False
        if not allowed:
            if token:
                store.finish_jira_receipt(site, root_id, token, "suppressed", "policy or source block")
            return
        marker = f"oh-factory Jira intake {receipt['token']}"
        if token and receipt["token"] == token and receipt["status"] == "sending":
            try:
                result = post_comment(comment_payload(f"Imported by OpenHands Factory. [{marker}]"))
                # An injected write sink may not provide a response. The live transport validates its result.
                if isinstance(result, dict):
                    issue_id(result["id"])
            except (StageBlocked, KeyError, ValueError, TypeError, AttributeError):
                store.finish_jira_receipt(site, root_id, token, "uncertain", "comment outcome unavailable")
            else:
                store.finish_jira_receipt(site, root_id, token, "sent")
        elif find_comment is not None:
            try:
                found = find_comment(marker)
            except StageBlocked:
                found = False
            if found:
                store.finish_jira_receipt(site, root_id, receipt["token"], "sent")
            elif receipt["status"] == "sending":
                store.finish_jira_receipt(site, root_id, receipt["token"], "uncertain",
                                          "comment marker could not be confirmed")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def jira_transport(site, env):
    email, token = env.get(site.email_env), env.get(site.token_env)
    if not email or not token:
        raise StageBlocked("configured Jira credentials are unavailable", "JiraAuthRequired")
    encoded = base64.b64encode(f"{email}:{token}".encode()).decode()
    opener = build_opener(_NoRedirect())

    def request(method, path, data=None):
        headers = {"Authorization": f"Basic {encoded}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(site.origin + "/rest/api/3/" + path, headers=headers, method=method,
                      data=json.dumps(data).encode() if data is not None else None)
        try:
            with opener.open(req, timeout=30) as response:
                raw = response.read(8_000_001)
            if len(raw) > 8_000_000:
                raise ValueError
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except HTTPError as exc:
            exc.close()
            raise incomplete(f"Jira request failed (HTTP {exc.code})") from None
        except (OSError, URLError, HTTPException, ValueError):
            raise incomplete("Jira request failed or returned an invalid response") from None

    return request


def _page_items(request, search):
    cursor = None
    seen = set()
    for _ in range(PAGE_LIMIT):
        payload = dict(search)
        if cursor:
            payload["nextPageToken"] = cursor
        page = request("POST", "search/jql", payload)
        if (not isinstance(page.get("issues"), list) or type(page.get("isLast")) is not bool
                or page.get("warningMessages") or page.get("errorMessages")):
            raise incomplete("Jira search returned an incomplete page")
        yield from page["issues"]
        cursor = page.get("nextPageToken")
        if page["isLast"] and not cursor:
            return
        if page["isLast"] or not isinstance(cursor, str) or not cursor or cursor in seen:
            raise incomplete("Jira search returned a missing or repeated cursor")
        seen.add(cursor)
    raise incomplete("Jira search exceeded the page limit")


def _revision(value):
    parsed = parse_timestamp(value)
    if parsed.utcoffset() is None:
        raise ValueError
    return parsed.timestamp()


class JiraIntake:
    def __init__(self, factory, site, request=None):
        self.factory, self.site = factory, site
        if not site.enabled or not site.live_acceptance.strip():
            raise StageBlocked("enable the Jira site after recording live acceptance", "JiraSiteDisabled")
        self.request = request if request is not None else jira_transport(site, factory.c.jira_env)
        self.types = {site.epic_type_id: ("Epic", 1), site.story_type_id: ("Story", 0),
                      site.subtask_type_id: ("Subtask", -1)}
        self.fields = sorted({"parent", "issuetype", "project", "components", "summary", "description",
                              "issuelinks", "status", "labels", "updated", site.acceptance_field})
        self.secrets = tuple(value for value in factory.c.jira_env.values() if value)

    def _reader(self):
        if self.request("GET", "myself").get("accountId") != self.site.reader_account_id:
            raise incomplete("Jira credentials do not match the accepted reader account")

    def _kind(self, type_id, level):
        kind, expected = self.types[issue_id(type_id)]
        if type(level) is not int or level != expected:
            raise ValueError
        return kind

    def _read(self, ref):
        result = self.request("GET", f"issue/{ref}?{urlencode({'fields': ','.join(self.fields)})}")
        try:
            sid = issue_id(result["id"])
            key = result["key"]
            if not re.fullmatch(KEY, key) or (re.fullmatch(JIRA_ID, ref) and sid != ref):
                raise ValueError
            f = result["fields"]
            kind = self._kind(f["issuetype"]["id"], f["issuetype"]["hierarchyLevel"])
            project, title = f["project"]["key"], f["summary"]
            parent = issue_id(f["parent"]["id"]) if f.get("parent") is not None else None
            if not all(isinstance(f[k], list) for k in ("components", "labels", "issuelinks")):
                raise ValueError
            components = sorted({issue_id(it["id"]) for it in f["components"]})
            category = f["status"]["statusCategory"]["key"]
            if not category or not isinstance(category, str):
                raise ValueError
            description = extract_adf_text(f["description"])
            acceptance = extract_adf_text(f[self.site.acceptance_field])
            if (not re.fullmatch(JIRA_PROJECT, project) or not isinstance(title, str)
                    or not title.strip() or not isinstance(acceptance, str)
                    or not isinstance(description, str) or not acceptance.strip()):
                raise ValueError
            body = description if self.site.acceptance_field == "description" else (
                f"{description}\n\nAcceptance criteria\n{acceptance}"
            )
            if any(secret in title or secret in body for secret in self.secrets):
                raise incomplete("Jira requirements contain a configured credential value")
            deps = set()
            for link in f["issuelinks"]:
                direction = self.site.dependency_links.get(issue_id(link["type"]["id"]))
                if direction:
                    field = f"{direction}Issue"
                    opposite = "outwardIssue" if direction == "inward" else "inwardIssue"
                    if field in link:
                        deps.add(issue_id(link[field]["id"]))
                    elif opposite not in link:
                        raise ValueError
            return {"id": sid, "key": key, "parent": parent, "project": project, "type": kind,
                    "components": components, "title": title, "body": body, "deps": sorted(deps),
                    "revision": _revision(f["updated"]), "open": category != "done",
                    "ready": self.site.ready_label in f["labels"]}
        except (TypeError, KeyError, ValueError, AttributeError, OverflowError, RecursionError):
            raise incomplete(f"Jira issue {ref} lacks verified routing, requirements or hierarchy fields") from None

    _RELATIONSHIP = (
        "{ id: issue.id, parent: issue.parent?.id, type: issue.issueType.id, "
        "level: issue.issueType.hierarchyLevel, children: issue.childIssues.map(c => c.id) }"
    )

    def _evaluate(self, sid, expression):
        payload = {"expression": expression, "context": {"issue": {"id": int(sid)}}}
        response = self.request("POST", "expression/evaluate", payload)
        if "value" not in response or response.get("errors") or response.get("errorMessages"):
            raise incomplete(f"Jira expression did not verify issue {sid}")
        return response["value"]

    def _relationship_fields(self, item):
        if not isinstance(item["children"], list):
            raise ValueError
        return {"id": issue_id(item["id"]), "parent": issue_id(item["parent"]) if item["parent"] is not None else None,
                "type": self._kind(item["type"], item["level"]),
                "children": sorted(issue_id(sid) for sid in item["children"])}

    def _relationship(self, sid):
        try:
            value = self._relationship_fields(self._evaluate(sid, self._RELATIONSHIP))
            if value["id"] != sid:
                raise ValueError
            return value
        except (KeyError, TypeError, ValueError):
            raise incomplete(f"Jira relationship read was incomplete for {sid}") from None

    def _resolve(self, ref, expected_id=None, remember=None):
        candidate = self._read(ref)
        if expected_id and candidate["id"] != expected_id:
            raise incomplete("Jira ready search returned a conflicting key and ID")
        if remember is not None:
            remember.append(candidate["id"])
        relation = self._relationship(candidate["id"])
        if any(candidate[k] != relation[k] for k in ("parent", "type")):
            raise incomplete(f"Jira parent or type disagrees for {candidate['id']}")
        if candidate["parent"] is None:
            return candidate, candidate
        if remember is not None:
            remember.append(candidate["parent"])
        root = self._read(candidate["parent"])
        expected_kind = {"Subtask": "Story", "Story": "Epic"}.get(candidate["type"])
        if root["parent"] is not None or root["type"] != expected_kind:
            raise incomplete(f"Jira issue {candidate['id']} has unsupported ancestry")
        return candidate, root

    def _closing(self, root, initial):
        describe = (
            "(i) => ({ id: i.id, parent: i.parent?.id, type: i.issueType.id, level: i.issueType.hierarchyLevel, "
            "children: i.childIssues.map(c => c.id), "
            "project: i.project.key, components: i.components.map(c => c.id), "
            "status: i.status.category.key, labels: i.labels, revision: i.updated.toISOString() })"
        )
        expression = f"let describe = {describe}; [issue].concat(issue.childIssues).map(i => describe(i))"
        value = self._evaluate(root["id"], expression)
        originals = {i["id"]: i for i in initial}
        try:
            if not isinstance(value, list) or not value:
                raise ValueError
            result = []
            for item in value:
                fresh = self._relationship_fields(item)
                previous = originals[fresh["id"]]
                project = item["project"]
                components = sorted({issue_id(c) for c in item["components"]})
                if (not re.fullmatch(JIRA_PROJECT, project) or not isinstance(item["labels"], list)
                        or not isinstance(item["components"], list) or not isinstance(item["status"], str)
                        or not item["status"]):
                    raise ValueError
                # Run route resolution before rejecting a revised snapshot so ambiguity is actionable.
                resolve_route(self.site.route_map, {**fresh, "project": project, "components": components})
                if (any(fresh[k] != previous[k] for k in ("parent", "type", "children"))
                        or (item["status"] != "done") != previous["open"]
                        or (self.site.ready_label in item["labels"]) != previous["ready"]):
                    raise incomplete(f"Jira relationships or readiness changed during verification for {fresh['id']}")
                if project != previous["project"] or components != previous["components"]:
                    raise StageBlocked(f"Jira routing fields changed during verification for {fresh['id']}",
                                       "RequirementsChanged")
                if _revision(item["revision"]) != previous["revision"]:
                    raise incomplete(f"Jira revision changed during verification for {fresh['id']}; retry preflight")
                result.append({**previous, **fresh})
            if result[0]["id"] != root["id"]:
                raise ValueError
            _snapshot(result)
            return result
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise incomplete(f"Jira closing read was incomplete for {root['id']}") from None

    def _comment(self, sid, payload):
        if self.site.reader_account_id != self.site.comment_author_account_id:
            raise StageBlocked("Jira comment author differs from the authenticated reader", "JiraAuthRequired")
        result = self.request("POST", f"issue/{sid}/comment", payload)
        issue_id(result["id"])
        if result.get("author", {}).get("accountId") != self.site.comment_author_account_id:
            raise incomplete("Jira comment response did not confirm the expected author")
        return result

    def _find_comment(self, sid, marker):
        offset, matches, seen, expected_total = 0, set(), set(), None
        for _ in range(PAGE_LIMIT):
            query = urlencode({"startAt": offset, "maxResults": 100})
            page = self.request("GET", f"issue/{sid}/comment?{query}")
            try:
                comments, total = page["comments"], page["total"]
                if (not isinstance(comments, list) or type(total) is not int or total < 0
                        or page["startAt"] != offset or offset + len(comments) > total
                        or (expected_total is not None and expected_total != total)):
                    raise ValueError
                expected_total = total
                for comment in comments:
                    cid = issue_id(comment["id"])
                    if cid in seen:
                        raise ValueError
                    seen.add(cid)
                    if (comment["author"]["accountId"] == self.site.comment_author_account_id
                            and extract_adf_text(comment["body"]) == f"Imported by OpenHands Factory. [{marker}]"):
                        matches.add(cid)
                offset += len(comments)
                if offset == total:
                    return len(matches) == 1
                if not comments:
                    raise ValueError
            except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
                raise incomplete("Jira comment reconciliation returned an incomplete page") from None
        raise incomplete("Jira comment reconciliation exceeded the page limit")

    def _import(self, candidate, root):
        sid, origin = root["id"], self.site.origin
        try:
            try:
                initial, seq = self._preflight(candidate, root)
            except StageBlocked as exc:
                self._failed([candidate["id"], sid], exc)
                raise
            return import_verified_snapshot(
                self.factory, site=origin, routes=self.site.route_map, initial=initial,
                final=lambda: self._closing(root, initial),
                configured_site=self.site, observed_seq=seq,
                post_comment=lambda payload: self._comment(sid, payload),
                find_comment=lambda marker: self._find_comment(sid, marker),
            )
        except StageBlocked as exc:
            raise StageBlocked(f"Jira root {root['key']} ({sid}) - {exc}", exc.code) from None

    def _preflight(self, candidate, root):
        store = self.factory.store
        sid, origin = root["id"], self.site.origin
        row = store.jira_source(origin, sid)
        seq = row["block_seq"] if row else None
        relationship = self._relationship(sid)
        if any(root[k] != relationship[k] for k in ("parent", "type")):
            raise incomplete(f"Jira root changed during preflight for {sid}")
        # Explicit parent search is independent of the ready search and of the relationship expression.
        observed = []
        try:
            for item in _page_items(self.request, {"jql": f"parent = {sid}", "fields": ["key"], "maxResults": 50}):
                observed.append(issue_id(item["id"]))
        except (KeyError, TypeError, ValueError):
            raise incomplete(f"Jira search returned an invalid child identity for {sid}") from None
        verify_child_ids(sid, relationship["children"], observed)
        if candidate["id"] != sid and candidate["id"] not in observed:
            raise incomplete(f"Jira root {sid} does not confirm candidate {candidate['id']}")
        initial = [{**root, **relationship}]
        for child_id in sorted(observed):
            child = self._read(child_id)
            relation = self._relationship(child_id)
            if any(child[k] != relation[k] for k in ("parent", "type")):
                raise incomplete(f"Jira child changed during preflight for {child_id}")
            initial.append({**child, **relation})
        _snapshot(initial)
        return initial, seq

    def _failed(self, ids, exc):
        # A failed boundary already persisted its precise outcome. Close failures occurring in reads as well.
        _block_owned(self.factory.store, self.site.origin, [sid for sid in ids if sid], exc)

    def submit(self, key):
        if not re.fullmatch(KEY, key):
            raise StageBlocked("supply a valid Jira issue key", "InvalidJiraKey")
        origin = self.site.origin
        store = self.factory.store
        ids = [r[0] for r in store.db.execute(
            "SELECT source_id FROM jira_keys WHERE site=? AND issue_key=?", (origin, key))]
        try:
            self._reader()
            # Remember the ID immediately after the lookup, even if its relationship read fails.
            candidate, root = self._resolve(key, remember=ids)
        except StageBlocked as exc:
            self._failed(ids, exc)
            raise
        return self._import(candidate, root)

    def poll(self):
        self._reader()
        store, origin = self.factory.store, self.site.origin
        with store.db:
            store.db.execute("INSERT OR IGNORE INTO jira_poll_baselines VALUES (?,?)", (origin, time.time()))
        baseline = store.db.execute("SELECT first_run FROM jira_poll_baselines WHERE site=?", (origin,)).fetchone()[0]
        results, roots, handoffs = [], set(), 0
        for item in _page_items(self.request, ready_search(self.site.ready_label)):
            ids = []
            try:
                sid, key = issue_id(item["id"]), item["key"]
                if not re.fullmatch(KEY, key):
                    raise ValueError
                ids.append(sid)
                if _revision(item["fields"]["updated"]) < baseline and not store.jira_source(origin, sid):
                    continue
                candidate, root = self._resolve(key, expected_id=sid, remember=ids)
                if root["id"] in roots:
                    continue
                roots.add(root["id"])
                if not root["open"] or not root["ready"]:
                    continue
                previous = store.jira_source(origin, root["id"])
                if previous is None and handoffs >= self.site.max_new_per_run:
                    continue
                ids.clear()  # The graph boundary now owns failure persistence.
                graph = self._import(candidate, root)
                if previous is None:
                    handoffs += 1
                results.append({"key": root["key"], "feature_id": graph["feature_id"], "status": graph["status"]})
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                exc = incomplete("Jira ready search returned an invalid candidate")
                self._failed(ids, exc)
                results.append({"error_code": exc.code, "error": str(exc)})
            except StageBlocked as exc:
                self._failed(ids, exc)
                results.append({"error_code": exc.code, "error": str(exc)})
        return results
