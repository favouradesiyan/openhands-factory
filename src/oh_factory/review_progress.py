"""Auditable review dispositions over existing immutable repair receipts."""

import json

PREFIX = "REVIEW_PROGRESS: "


def findings(policy, stage=None):
    """Keep every rejected occurrence, including identical feedback on other inputs."""
    result = []
    for receipt in policy.get("receipts", []):
        if receipt["kind"] != "reject" or receipt["stage"] == "checks":
            continue
        if stage and receipt["stage"] != stage:
            continue
        report = receipt.get("progress")
        blockers = report["new_blockers"] if report is not None else [{
            "finding": receipt["input"].get("output", ""), "classification": "legacy unclassified rejection"}]
        for index, blocker in enumerate(blockers):
            result.append({**blocker, "id": f"{receipt['key']}:{index}", "stage": receipt["stage"],
                           "input_sha": receipt["input"]["input_sha"],
                           "content_identity": receipt.get("content_identity"),
                           "evidence_id": receipt["input"]["evidence_id"]})
    return result


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate progress field")
        result[key] = value
    return result


def validate(policy, stage, input_sha, output):
    """Validate references and explicit claims; the independent reviewer checks truth."""
    from .delivery import approved
    known = findings(policy, stage)
    lines = [line for line in output.splitlines() if line.startswith("REVIEW_PROGRESS:")]
    if not lines and not known:
        return None  # Legacy first-pass verdicts remain readable.
    if len(lines) != 1 or not lines[0].startswith(PREFIX) or len(lines[0]) > 32_000:
        raise ValueError("include exactly one bounded REVIEW_PROGRESS JSON line")
    try:
        report = json.loads(lines[0][len(PREFIX):], object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as exc:
        raise ValueError("REVIEW_PROGRESS must contain valid JSON") from exc
    if not isinstance(report, dict) or set(report) != {"dispositions", "new_blockers", "suggestions"}:
        raise ValueError("progress needs dispositions, new_blockers and suggestions")
    for field in report:
        if not isinstance(report[field], list) or len(report[field]) > (250 if field == "dispositions" else 50):
            raise ValueError("progress list exceeds its bounded item count")
    for item in report["dispositions"]:
        if (not isinstance(item, dict) or set(item) != {"id", "status", "evidence"}
                or item["status"] not in ("addressed", "unresolved", "reversed")
                or not isinstance(item["id"], str)
                or not isinstance(item["evidence"], str) or not item["evidence"].strip()):
            raise ValueError("each disposition needs an ID, status and concrete evidence")
    ids = [item["id"] for item in report["dispositions"]]
    if len(ids) != len(set(ids)) or set(ids) != {item["id"] for item in known}:
        raise ValueError("provide exactly one disposition for every listed finding")
    dispositions = {item["id"]: item for item in report["dispositions"]}
    for item in known:
        if dispositions[item["id"]]["status"] != "addressed":
            continue
        current_content = policy.get("diff_inputs", {}).get(input_sha) if stage == "diff_reviewer" else None
        if stage == "diff_reviewer" and (not item["content_identity"] or not current_content):
            raise ValueError("diff content identity unavailable; inspect original commit/base evidence "
                             "and provide an evidence-backed reversal, or retain the unresolved finding")
        if (item["input_sha"] == input_sha
                or (current_content is not None and item["content_identity"] == current_content)):
            raise ValueError("unchanged/previously rejected content needs an explicit evidence-backed reversal")
    for item in report["new_blockers"]:
        if (not isinstance(item, dict) or set(item) != {"finding", "acceptance", "evidence", "why_new"}
                or any(not isinstance(value, str) or not value.strip() for value in item.values())):
            raise ValueError("new blockers need a finding, acceptance failure, evidence and why_new")
    if any(not isinstance(item, str) for item in report["suggestions"]):
        raise ValueError("optional suggestions must be strings")
    unresolved = any(item["status"] == "unresolved" for item in report["dispositions"])
    if approved(output) and (unresolved or report["new_blockers"]):
        raise ValueError("approval cannot leave unresolved findings or new blockers")
    if approved(output, "REJECT") and not (unresolved or report["new_blockers"]):
        raise ValueError("rejection must identify an unresolved or genuinely new blocker")
    return report


def progress(data):
    policy = data.get("initial_repair")
    if not policy:
        return None
    receipts = policy.get("receipts", [])
    ledger = findings(policy)
    dispositions = {}
    for review in policy.get("reviews", []):
        for item in (review.get("progress") or {}).get("dispositions", []):
            dispositions[item["id"]] = {**item, "review_input_sha": review["input_sha"],
                                         "review_evidence_id": review["evidence_id"]}
    ledger = [{**item, "disposition": dispositions.get(item["id"], {"status": "unresolved"})}
              for item in ledger]
    texts = [" ".join(item["finding"].split()) for item in ledger]
    used = len(receipts)
    complete = bool(data.get("reviewed_sha"))
    return {"reserved": used, "limit": policy["limit"],
            "normal_used": min(used, 3), "normal_limit": min(policy["limit"], 3),
            "buffer_used": max(0, used - 3), "buffer_limit": max(0, policy["limit"] - 3),
            "phase": "buffer" if used > 3 else "normal",
            "substantive_repairs": sum(r["kind"] == "reject" for r in receipts),
            "format_repairs": sum(r["kind"] == "format" for r in receipts),
            "first_pass": used == 0 if complete else None,
            "within_three": used <= 3 if complete else None,
            "repeated_findings": len(texts) - len(set(texts)) + sum(
                item["status"] == "unresolved" for review in policy.get("reviews", [])
                for item in (review.get("progress") or {}).get("dispositions", [])),
            "findings": ledger}


def instructions(data, stage):
    policy = data.get("initial_repair", {})
    if not policy.get("receipts"):
        return ""
    summary = progress(data)
    ledger = [item for item in summary["findings"]
              if not stage.endswith("reviewer") or item["stage"] == stage]
    text = ("\n\nReview progress (reviewer assertions, not machine proof): "
            + json.dumps({key: value for key, value in summary.items() if key != "findings"})
            + "\nFinding occurrences: " + json.dumps(ledger, ensure_ascii=False)
            + "\nAddress concrete acceptance failures; optional suggestions are not blockers. "
              "Explain genuinely new blockers and cite specific evidence. Before buffer work, "
              "state the progress made and exact remaining failure. Changing a digest is not proof. ")
    if stage.endswith("reviewer"):
        text += ("For every occurrence, provide a disposition. A previously rejected identical input "
                 "can only be cleared by an explicit evidence-backed reversal of the old rejection. "
                 "Use exactly one JSON line before the final verdict: REVIEW_PROGRESS: "
                 '{"dispositions":[{"id":"listed ID","status":"addressed|unresolved|reversed",'
                 '"evidence":"specific check/code/acceptance evidence"}],"new_blockers":'
                 '[{"finding":"concrete failure","acceptance":"violated requirement",'
                 '"evidence":"reproducer/check evidence","why_new":"why not previously identified"}],'
                 '"suggestions":["optional only"]}. Use empty arrays when appropriate. '
                 "Never approve with unresolved findings or new blockers. A format correction reruns "
                 "only the reviewer and consumes the same saved repair budget.")
    return text
