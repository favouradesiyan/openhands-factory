# Issue 28 implementation plan

Use the existing `issue-28-run-navigation` worktree. All implementation and review fixtures use disposable state. The original blocked issue-25 run, its five review rounds, and its separate worktree are evidence to preserve. Review the child against the checklist below in one pass.

## Reuse and files

The [extension catalog](https://github.com/OpenHands/extensions/tree/main/skills) includes GitHub issue-to-PR, PR reviewer and delivery watchdog, GitLab issue-to-MR and Jira issue-to-PR. These stations own delivery automation. The [Canvas app contract](https://github.com/OpenHands/extensions/blob/main/skills/canvas-extension-api/SKILL.md) provides Agent Server app hosting. [SDK persistence](https://docs.openhands.dev/sdk/guides/convo-persistence) supplies per-conversation state. A factory run spans conversations and can have a delivery failure before its first stage. Its source, publication and attempt sequence already live in factory SQLite.

| Planned file | Change and justification |
| --- | --- |
| `src/oh_factory/dashboard.py` | Project safe source/publication metadata and usable times once in `Dashboard.snapshot`, which feeds both read-only run endpoints. Reuse its read transaction, response-scoped Redactor, opaque keys, lifecycle precedence and log activity. |
| `src/oh_factory/coordinator.py`, `src/oh_factory/state.py` | At first creation of a manual job through `run_job`, explicitly persist a distinct manual discriminator in the existing `runs.source_kind` column via the insert in `seed_job`. Existing callers retain their semantics and existing rows win on conflict. This small write at intake distinguishes future explicit manual briefs from indistinguishable historical defaults. No schema upgrade or retrospective relabelling. |
| `src/oh_factory/static/app.js`, `style.css` | Reuse the page shell, hash routes, polling cadence, DOM text nodes and native disclosures. Add the factory-specific summaries, responsive layout and stable refresh behavior here. The existing `index.html` already supplies viewport metadata and landmarks. |
| `tests/test_dashboard.py` | Extend the real HTTP, SQLite, fake SCM, redaction and static-bundle fixtures. Test response bytes as well as displayed behavior. |
| `docs/dashboard.md` | Document source labels, recorded publication semantics, unknown times and the desktop/narrow verification procedure. |

Continue using the bounded SDK `EventLog` and `LocalFileStore` reader and the existing redacted output. This slice requires no SDK extension, new endpoint, framework or runtime protocol.

## Implementation order

1. **Source and publication.** Keep the existing public fields on list and detail. Prefer the explicit delivery issue, then an issue-typed run reference. An issue with missing or rejected reference can display its recorded kind without an anchor. A newly explicit manual discriminator projects to API kind `brief`, label “Manual brief”, and null ref. Project ambiguous default `brief`, a missing source, or a job with only task/ID clues to `unknown` and “Source unknown”. Migration copies job timestamps and defaults the kind. Neither the presence of a runs row nor timestamps, task prose, IDs, status or attempt count prove source. Resuming an older job must preserve that uncertainty.
2. **Branch and draft.** Show a safely redacted recorded branch name as text even on a checkout failure, dry run or before publication. A saved draft URL is written after successful draft validation and is durable publication evidence even if a later repair is blocked. Display it as “Last confirmed draft”. Derive “Last confirmed branch” only from consistent persisted publication evidence, project identity and branch. Use the saved GitHub project or the saved GitLab web project prefix (including subgroups and self-hosted path prefixes), and quote branch path characters. A SHA, publication intent, status alone or a branch name is insufficient. Retain text when a link cannot be built. Render the same labels on both views.
3. **Validate before exposure.** Reuse the snapshot's single response-scoped Redactor, with no second Redactor, reset or extra allowance. Spend its budget in a fixed order:
   - *Structural pass, no Redactor calls.* Bound, parse and reject candidates, and assemble candidate links as pure string work.
   - *Existing payload pass.* Run the existing `redactor.clean(runs, redact_keys=False)` over every ordinary field, including stage output, checks, events and all `attempt_history[].detail`. Hold persisted issue/draft URLs, project paths, branch text and assembled links out of this pass. Existing evidence therefore gets at least the budget it receives on the baseline.
   - *Navigation pass, remaining budget only.* Then check each run's navigation values in response order: source ref, draft, branch text, then branch link. Every check, including decoded and as-transmitted forms, uses only what the payload pass left. If a check returns a changed value or increments `omissions`, null that link field and stop checking it. Branch text displays the Redactor's output, as it does today, so exhaustion shows the existing omission marker as plain text. A changed branch never feeds a link. Attach links only when they pass every check. Fixed enums such as source kind and labels are attached after, like `run_key`. Exhaustion never changes or omits ordinary evidence.

   On both run endpoints, reject any persisted SCM URL containing a query component, including an empty query. Check the original bounded URL before deriving project paths, choosing fallback references or assembling links. Suppress the whole affected link. Canonical issue, draft and tree links need only the path, so even benign query-bearing links are omitted. This avoids processing form-encoded values (where `+` can represent a space) or spending an additional decoding budget. For query-free issue/draft URLs, project paths and branch components, check persisted text and percent-decoded text before assembly or quoting. Bound input before decoding, reject malformed escapes and ambiguous nested encodings or decode within the same bounds. Check the final URL as transmitted and as decoded. Accept only absolute HTTP(S) links with a host, no userinfo, control characters or ambiguous browser path syntax. Parse the original encoded URL for structure so an encoded branch character such as %23 stays path data. If any representation is masked, omitted, over budget or invalid, return null in the relevant navigation field. Never reintroduce the original via fallback fields, raw navigation metadata, labels or hrefs. Sanitize any separately displayed branch text too. No navigation value enters the response without passing the navigation pass, and a URL changed during that pass becomes null. Keep ordinary output redaction, cache policy, text/window budgets, event/file caps and truncation behavior intact.
4. **Time calculations and strict JSON.**
   - Use separately validated timestamp copies for comparisons, activity ordering, staleness and subtraction. Keep the original structured evidence intact for fingerprint matching. Accept finite numeric Unix seconds within the JavaScript Date range (absolute value at most 8.64e12 seconds). Preserve zero at start and finish with explicit missing checks. Exclude invalid candidates from last-activity maxima, including SDK file mtimes. Return null when evidence is unavailable. A missing end may use the existing active-run clock or terminal fallback per current semantics. An explicitly invalid end must not fabricate a duration. Check every derived run elapsed/inactivity and stage duration for finiteness before serialization.
   - Pass the projected payload, including original decoded tokens, event data and attempt evidence, through the existing response-scoped Redactor before replacing any invalid numbers in those structures. Whole-object fingerprints depend on their original contents. Numeric normalization runs after both the payload and navigation passes from step 3.
   - On the cleaned response only, map surviving non-finite numbers to null recursively and invalid timestamp fields to null, preserving redaction markers and valid siblings. Serialize both run endpoints with strict JSON (`allow_nan=False`). A bad record should still return HTTP 200 with usable neighboring fields.
   - In JS check the input type, finiteness and `date.getTime()` before formatting dates. Show a dash for missing, redacted or unusable fields and render Unix zero and zero seconds normally.
5. **Run presentation.** Put project/run, textual status, current stage and completed/total recorded stages together. Use the persisted stage order and keep publication or blocked status visible when every agent stage is complete. Handle delivery-only runs without reporting completion of an empty sequence. Use a responsive metadata grid for role, profile, model, timing, available usage and actionable errors.
   - Render each persisted attempt as a row or stacked card with number, outcome and time. Keep repeated and reassigned records in order.
   - Give each row its own native `<details>` with a focusable `<summary>` labelled “Attempt N evidence”. Inside, render the entire response-scoped, redacted `attempt_history[].detail` for that record as text. Use the existing API value verbatim, including omission markers for bounded output. Preserve multiline or non-JSON detail and handle a missing value as unknown. The closed row can show a short preview. After a retry, opening the earlier review must still reveal its own input SHA, usage and remaining evidence fields.
   - Put raw conversation/evidence IDs, output, checks and stage events in labelled keyboard-operable disclosures. Keep logs on their existing endpoint.
6. **Poll without disrupting reading.** Key panels and focus targets by route/run, opaque stage key and control purpose. For attempt disclosures include the attempt record’s stable identity within its stage, accounting for reassignment records that share an attempt number. Preserve both open and explicitly closed state, active control and document/panel scroll on same-route refresh. Apply running-log defaults only on first appearance. Capture state immediately before updating the DOM, keep unchanged nodes where practical, and restore focus without scrolling. Discard late responses for a previous route. New stages and panels take their own defaults. Fetch tails only for open logs and keep the user's scroll position as they read older lines. A link dropped for budget on one poll renders as unlinked text and must not move focus or close the attempt disclosures.

## Acceptance checks

- Exercise both HTTP endpoints for GitHub and self-hosted GitLab, run-only and delivery-only sources, explicit manual/ambiguous historical sources, missing metadata, pre-publication, publication intent, published draft and subsequent blocked repair. Include negative URL schemes, userinfo, raw and encoded credentials (including form-encoded query values on both issue and draft links), benign queries, budget exhaustion that drops links but leaves the retry evidence intact on a cold cache across two polls, and a safe branch containing a slash and hash. Verify the actual response has no rejected navigation value or clickable redaction placeholder. Compare disk snapshots across dashboard reads.
- Exercise legacy SQLite both before and after the stock coordinator migration on a disposable copy, including repeated opens. Assert identical source uncertainty and preserved attempts. Create a fresh manual job through the normal coordinator entry point as the positive control. Include feedback verification jobs seeded directly so they cannot accidentally acquire manual provenance.
- Exercise zero start/end, missing, invalid and opposite-sign extreme finite times for runs and stages. Strictly parse response bytes from both routes. Include a healthy sibling run so that failing the entire response cannot pass. On detail, capture a fingerprint for a synthetic tokens object containing Infinity and a distinct finite count. Assert the whole object stays masked, the count is absent from the response bytes, a separate non-finite cost becomes null, and a finite cost remains readable.
- Run `python -m pytest -q tests/test_dashboard.py`, then `python -m pytest` with live smoke disabled. Retain the existing opaque-handle, bounded redaction, oversized output, log tail and read-only HTTP tests.
- Serve a disposable multi-stage run locally. In a real browser at desktop (1280×800) and narrow (375×812) widths inspect list and detail, compare link labels/targets to the API without visiting an SCM, and verify readable attempts, focus visibility and no page-wide horizontal overflow. Include invalid and zero times. At **each width**, use two completed reviews with different input SHAs and usage. Tab to the earlier attempt’s summary, press Enter, and compare the displayed full text with that attempt’s redacted detail from the API. Confirm its SHA, usage, final evidence field and masking marker are readable. Open multiple panels, explicitly close a running log, keyboard-focus a summary and scroll mid-history. Update the fixture with a new attempt/stage and wait for at least two actual polls. Check fresh status, focus on the earlier attempt’s summary, its full evidence, other disclosures and scroll positions. Press Space to close that evidence and confirm it stays closed through another poll. Navigate to a different run during a pending refresh and verify isolation. Record viewport, observations and failures in review.
- The authorized delivery workflow owns Conventional Commits and the reviewed draft PR after the implementation and independent review gates. Planning, implementation and review stages use local checks and perform no commits, pushes, publication or release/tag. Runtime ownership and recovery (#26), remote health (#27), and long-output paging, log recovery and future metric capture (#25) stay with their respective work. Classify failures against this checklist. Record optional polish separately.

## Regression cases for the review findings

The following pytest cases are executable with this repository's existing test fixtures. Move them into the dashboard suite during implementation, reusing the module's existing imports. They assert the desired HTTP contract. The finite-cost control also protects masking that already works on the baseline.

```python
import json
import sqlite3
from urllib.parse import quote, urlencode
from urllib.request import urlopen

import pytest

from oh_factory.dashboard import Dashboard
from oh_factory.state import StateStore
from test_dashboard import dashboard, http, seed


def read_run(base, detail):
    path = "/api/run?id=fixture" if detail else "/api/runs"
    with urlopen(base + path, timeout=10) as response:
        body = response.read()
    def reject(token):
        raise ValueError(f"Nonstandard JSON number {token}")
    value = json.loads(body, parse_constant=reject)
    return body, value if detail else value[0]


@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("location", ["issue", "draft", "project"])
def test_encoded_navigation_credential(dashboard, detail, location):
    dash, store = dashboard
    seed(store)
    secret = "probe#credential"
    encoded = quote(secret, safe="")
    store.capture_environment({"FIXTURE_VALUE": secret})
    project = "https://gitlab.example/group/repo"
    if location == "project":
        project += "/" + encoded
    issue = project + "/-/issues/3"
    draft = project + "/-/merge_requests/7"
    store.save_delivery("fixture", {
        "status": "published", "branch": "topic", "repo": "42",
        "issue": issue + ("?v=" + encoded if location == "issue" else ""),
        "draft_url": draft + ("?v=" + encoded if location == "draft" else ""),
    })
    with http(dash) as base:
        body, run = read_run(base, detail)
    assert encoded.encode() not in body and secret.encode() not in body
    if location in ("issue", "project"):
        assert run["source"]["ref"] is None
    if location in ("draft", "project"):
        assert run["draft_url"] is None
    if location == "project":
        assert run["branch_url"] is None


@pytest.mark.parametrize("detail", [False, True], ids=["list", "detail"])
@pytest.mark.parametrize("location", ["issue", "draft"])
@pytest.mark.parametrize("value", ["fixture scoped value", "timeline"], ids=["form-credential", "benign"])
def test_query_bearing_scm_link_is_omitted(dashboard, detail, location, value):
    dash, store = dashboard
    seed(store)
    store.capture_environment({"FIXTURE_VALUE": "fixture scoped value"})
    project = "https://gitlab.example/group/repo"
    fields = {
        "issue": project + "/-/issues/3",
        "draft_url": project + "/-/merge_requests/7",
        "status": "published", "repo": "42", "branch": "topic",
    }
    field = "issue" if location == "issue" else "draft_url"
    query = urlencode({"view": value})
    fields[field] += "?" + query
    store.save_delivery("fixture", fields)
    with http(dash) as base:
        body, run = read_run(base, detail)
    assert query.encode() not in body
    if value == "fixture scoped value":
        assert b"fixture+scoped+value" not in body and value.encode() not in body
    assert run["source"]["ref"] == (None if location == "issue" else fields["issue"])
    assert run["draft_url"] == (None if location == "draft" else fields["draft_url"])
    if location == "draft":
        assert run["branch_url"] is None


@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("migrate", [False, True])
def test_ambiguous_legacy_source(dashboard, tmp_path, migrate, detail):
    dash, _ = dashboard
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE jobs(job_id TEXT PRIMARY KEY, project TEXT, task TEXT, created_at REAL)")
        db.execute("INSERT INTO jobs VALUES ('fixture','demo','an old task',100)")
    if migrate:
        StateStore(path).close()
    before = path.read_bytes()
    with http(Dashboard(dash.config, path)) as base:
        _, run = read_run(base, detail)
    assert path.read_bytes() == before
    assert run["source"]["kind"] == "unknown" and run["source"]["ref"] is None


@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("start,end,expected", [(-1e308, 1e308, None), (0, 0, 0)])
def test_strict_run_and_stage_duration(dashboard, detail, start, end, expected):
    dash, store = dashboard
    seed(store)
    with store.db:
        store.db.execute("UPDATE runs SET created_at=?, finished_at=?", (start, end))
        store.db.execute("UPDATE stages SET started_at=?, finished_at=?", (start, end))
    with http(dash) as base:
        _, run = read_run(base, detail)
    assert run["elapsed_seconds"] == expected
    if start == 0:
        assert run["started_at"] == 0
    if detail:
        assert run["stages"][0]["duration_seconds"] == expected

@pytest.mark.parametrize("cost,expected", [(0.25, 0.25), (float("-inf"), None)])
def test_strict_json_preserves_structured_token_redaction(dashboard, cost, expected):
    dash, store = dashboard
    seed(store)
    tokens = {"prompt_tokens": float("inf"), "completion_tokens": 87654321012345}
    store.capture_environment({"FIXTURE_USAGE": json.dumps(tokens, sort_keys=True)})
    with store.db:
        store.db.execute(
            "UPDATE stages SET tokens=?, cost=? WHERE job_id=? AND stage=?",
            (json.dumps(tokens), cost, "fixture", "implement"),
        )
    with http(dash) as base:
        body, run = read_run(base, detail=True)
    stage = run["stages"][0]
    assert stage["tokens"] == "[REDACTED]"
    assert b"87654321012345" not in body
    assert stage["cost"] == expected
    assert stage["model"] == "fake-default"

def seed_review_retry(store):
    store.begin_run("fixture", "demo")
    stage = "diff_reviewer"
    store.seed_job("fixture", "demo", "review fixture", [
        {"stage": stage, "role": stage, "profile": "codex", "model": "fake-default"}
    ])
    secret = "disposable-review-marker"
    store.capture_environment({"FIXTURE_REVIEW": secret})
    for sha, tokens in [("a" * 40, 17), ("b" * 40, 39)]:
        store.start_attempt("fixture", stage)
        store.complete("fixture", stage, "reviewed", {
            "input_sha": sha, "usage": {"prompt_tokens": tokens},
            "note": secret, "last_field": "end of evidence " + sha[:1],
        })


def test_prior_review_evidence_survives_retry(dashboard):
    dash, store = dashboard
    seed_review_retry(store)
    with http(dash) as base:
        body, run = read_run(base, detail=True)
    assert b"disposable-review-marker" not in body
    history = run["stages"][0]["attempt_history"]
    assert [a["attempt"] for a in history] == [1, 2]
    for row, sha, tokens in zip(history, ["a" * 40, "b" * 40], [17, 39], strict=True):
        assert json.loads(row["detail"]) == {
            "input_sha": sha, "usage": {"prompt_tokens": tokens},
            "note": "[REDACTED]", "last_field": "end of evidence " + sha[:1],
        }


import oh_factory.redaction as redaction_module
from oh_factory.redaction import Redactor

NAV_HOST = "nav-host.example"
NAV_BRANCH = "nav-branch-q7"


def seed_review_retry_with_links(store):
    seed_review_retry(store)
    project = f"https://{NAV_HOST}/group/repo"
    store.save_delivery("fixture", {
        "status": "published", "repo": "42", "branch": NAV_BRANCH,
        "issue": project + "/-/issues/3", "draft_url": project + "/-/merge_requests/7",
    })
    return project


def test_navigation_checks_spend_only_budget_left_after_evidence(dashboard, monkeypatch):
    dash, store = dashboard
    # A fixed clock makes every timing field, and so the text budget, deterministic.
    monkeypatch.setattr("oh_factory.dashboard.time.time", lambda: 1_700_000_000.0)
    project = seed_review_retry_with_links(store)
    calls, original = [], Redactor._string

    def spy(self, value, mode, sanitize):
        calls.append((value, self.remaining_text))
        return original(self, value, mode, sanitize)

    monkeypatch.setattr(Redactor, "_string", spy)
    run = dash.snapshot("fixture")[0]
    monkeypatch.setattr(Redactor, "_string", original)
    # Positive control: an ample budget keeps every link.
    assert run["source"]["ref"] == project + "/-/issues/3"
    assert run["draft_url"] == project + "/-/merge_requests/7"
    assert run["branch_url"] == project + "/-/tree/" + NAV_BRANCH
    nav = [i for i, (v, _) in enumerate(calls) if NAV_HOST in v or NAV_BRANCH in v]
    evidence = [i for i, (v, _) in enumerate(calls) if "end of evidence" in v]
    assert nav and evidence and nav[0] > evidence[-1]
    # Leave too little budget for any link once the evidence has been processed.
    spent = redaction_module.MAX_RESPONSE_TEXT - calls[nav[0]][1]
    monkeypatch.setattr(redaction_module, "MAX_RESPONSE_TEXT", spent + 16)
    with http(dash) as base:
        polls = [read_run(base, detail=True)]
        store.capture_environment({"FIXTURE_ROTATED": "fresh cold cache value"})
        polls.append(read_run(base, detail=True))
    for body, run in polls:
        assert NAV_HOST.encode() not in body
        assert run["source"]["ref"] is None and run["draft_url"] is None
        assert run["branch_url"] is None
        history = run["stages"][0]["attempt_history"]
        for row, sha, tokens in zip(history, ["a" * 40, "b" * 40], [17, 39], strict=True):
            assert json.loads(row["detail"]) == {
                "input_sha": sha, "usage": {"prompt_tokens": tokens},
                "note": "[REDACTED]", "last_field": "end of evidence " + sha[:1],
            }

```

### Browser regression for per-attempt evidence

Serve the disposable `seed_review_retry_with_links` fixture through the existing `http(dash)` helper. Use the same fixed clock and reduced `MAX_RESPONSE_TEXT` as `test_navigation_checks_spend_only_budget_left_after_evidence`, so the links are dropped for budget while the retry evidence remains complete. Run the following check with local Chrome and Playwright, passing the loopback base URL as the first argument and a viewport width as the second. Run once with 1280 and once with 375. While the script waits for polls, the harness rotates a fingerprint with `capture_environment` once to cool the redaction cache. Use this regression alongside the polling and scroll checks above.

```javascript
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

async function checkEarlierReview(base, width) {
  const browser = await chromium.launch({ channel: 'chrome' });
  try {
    const page = await browser.newPage({ viewport: { width, height: width === 375 ? 812 : 800 } });
    const response = await page.request.get(base + '/api/run?id=fixture');
    assert.equal(response.status(), 200);
    const run = await response.json();
    const [earlier, retry] = run.stages[0].attempt_history;
    assert.equal(JSON.parse(earlier.detail).input_sha, 'a'.repeat(40));
    assert.equal(JSON.parse(retry.detail).input_sha, 'b'.repeat(40));
    await page.goto(base + '/#run=' + encodeURIComponent(run.run_key));
    const control = page.locator('summary').filter({ hasText: /^Attempt 1 evidence$/ });
    await control.waitFor({ timeout: 5000 });
    const panel = control.locator('..');
    await control.focus();
    await page.keyboard.press('Enter');
    const full = panel.locator('pre');
    await full.waitFor({ state: 'visible' });
    assert.equal(await full.textContent(), earlier.detail);
    assert.equal(JSON.parse(await full.textContent()).usage.prompt_tokens, 17);
    for (let poll = 0; poll < 2; poll++) {
      await page.waitForResponse(r => r.url().includes('/api/run?') && r.status() === 200);
    }
    // Budget-dropped links stay text, and the earlier evidence stays open and focused.
    assert.equal(await page.locator('a[href*="nav-host.example"]').count(), 0);
    assert.equal(await full.textContent(), earlier.detail);
    assert.ok(await control.evaluate(node => node === document.activeElement));
    await page.keyboard.press('Space');
    await full.waitFor({ state: 'hidden' });
  } finally {
    await browser.close();
  }
}

checkEarlierReview(process.argv[2], Number(process.argv[3])).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
```

The principal tradeoffs are deliberate. Some genuine historical manual briefs will display “Source unknown” because the original provenance was lost. A privacy budget can suppress an otherwise valid link. Last-confirmed links can become stale after publication. These cases should remain understandable without network probes or backfilling history.

## Planner verification

On baseline `f3ab934`, all 84 existing dashboard tests passed. The full credential-free suite passed 515 tests and skipped the live smoke test.

| Added checks, run on disposable fixtures | Baseline result |
| --- | --- |
| 26 pytest cases above | Two passed. The finite-cost masking control passed, and the retry API returned both complete redacted details with distinct SHAs and usage. The 24 expected failures cover navigation, provenance, time handling, strict JSON and budget order. The budget-order case passed its ample-budget link control and then failed because the baseline sends navigation text to the Redactor before the attempt evidence. |
| Chrome at 1280×800 and 375×812 | Earlier round, `seed_review_retry`: at each width a keyboard control opened the existing combined history, read the earlier attempt’s complete redacted detail and closed it. The per-attempt regression failed at each width waiting for the earlier row’s own summary. The budget-limited polling variant has not been run because Playwright is not installed in this worktree. It is an implementation gate. |

Implementation acceptance requires all 26 pytest cases and the budget-limited per-attempt browser case at both widths to pass, followed by the full scoped checklist including the multi-poll, focus and scroll checks.
