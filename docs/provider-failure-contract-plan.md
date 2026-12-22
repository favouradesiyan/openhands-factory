# Released ACP provider-failure contract (#52)

## Reuse and bounded scope

Reuse the released Codex ACP 2.16.2 source at
`d2dce1d8d893bb89d0a12002a5958f0ad75eadc5`, its existing local mock Responses
server, the installed OpenHands SDK 1.67 conversation/retry machinery, the
factory's verified ACP executor, and the existing fake SCM/delivery fixtures.
The extensions survey in `fallback-sdk-prerequisites.md` applies: intake and
review skills do not provide this provider-to-coordinator error contract.
No new runtime manager, ACP implementation, provider classifier, or retry policy.

Add an opt-in credential-free integration test, skipped in ordinary CI unless
an explicitly supplied, prepared adapter source checkout is available. Run it
with fresh temporary HOME, CODEX_HOME, persistence and workspace paths, an
allowlisted environment, and a loopback mock provider requiring no credential.
Reuse the upstream mock server via a small test-only Node launcher rather than
copying the Responses protocol fixture. Pin/check the adapter version and
document the exact source revision and resolved app-server dependency version.
Disable plugin discovery explicitly using upstream's fixture configuration so
a fresh home cannot fetch curated plugins. Skip only when the opt-in path is
unset; an explicitly supplied invalid checkout must fail. Model identifiers here
are fixture routing inputs, not proof of live model availability.

## Cases and assertions

1. A real adapter/app-server terminal HTTP provider failure travels through the
   SDK to a failed factory review, never a successful/malformed verdict. Known
   transient structured data opens the existing circuit. Initial Delivery keeps
   repair receipts unchanged and requires workspace drain before any replacement
   worker; a terminal failure alone is not shutdown proof. Reopening state and
   resubmitting must preserve that barrier and evidence.
2. An unknown/non-recoverable structured terminal failure stays failed without
   manufacturing provider fallback authority or spending a repair receipt.
3. Ordinary successful text quoting an outage is still review output, not a
   provider outage. A substantive rejection retains normal review accounting.

Use a bounded subprocess/test timeout and fixture-owned process cleanup. Inspect
mock requests to prove the loopback path was exercised. Never use personal login
homes or live provider/SCM credentials. Keep generated logs outside the repository.

Update troubleshooting and fallback documentation with observed results and
explicit limits: this local integration does not prove remote typed errors,
remote turn-bound identity, all-worker drain, or safe recovery of retained old
malformed reviews. Do not upgrade the active runtime or close #52/#16/#26.

## Running the local contract

This opt-in test needs Node.js, Git and a POSIX host (macOS or Linux). It uses
the factory checkout's own Python virtual environment with `.[test]` installed.
Prepare the adapter outside any production checkout or login home:

```sh
git clone --no-checkout --filter=blob:none https://github.com/agentclientprotocol/codex-acp.git /tmp/factory-acp-contract-upstream
git -C /tmp/factory-acp-contract-upstream checkout --detach d2dce1d8d893bb89d0a12002a5958f0ad75eadc5
npm --prefix /tmp/factory-acp-contract-upstream ci --ignore-scripts --no-audit --no-fund
OH_FACTORY_ACP_CONTRACT_SOURCE=/tmp/factory-acp-contract-upstream .venv/bin/python -m pytest tests/test_released_acp_contract.py -q
```

Dependency preparation needs network access. The tests then use a loopback
Responses fixture, no provider credentials, fake SCM, temporary homes and
read-only adapter mode. They check the clean source revision, adapter 2.16.2 and
resolved app-server package 0.179.0 before dispatch. A POSIX wall-clock timer
aborts each case after 120 seconds and unwinds SDK-owned subprocess cleanup.
Only SDK retry waits of 5/15/30 seconds are accelerated; process shutdown polling
keeps real sleeps. The helper records upstream `promptRequests`, excluding
background title generation from the review-model assertion.

Unset `OH_FACTORY_ACP_CONTRACT_SOURCE` skips the four cases in ordinary CI.
Supplying a broken or different checkout fails instead of silently skipping.
Changing either upstream version requires rechecking the contract and updating
these explicit assertions; this is not a runtime upgrade procedure.

## Verified on 22 December 2026

All four real adapter/app-server cases passed against SDK 1.67.0. The typed
503 preserved `httpConnectionFailed.httpStatusCode = 503` and opened a circuit;
`modelNotFound` remained unclassified. Both failures used one coordinator attempt
with three internal SDK retries, spent no repair receipts, and refused another
worker after reopening state. Quoted outage text completed normally. A genuine
rejection reserved one repair and retained the original completed review snapshot.
The invalid-checkout negative control failed as required. The connected fallback,
initial-repair and documentation suite passed 161 tests, with these four opt-in
cases skipped when the environment variable was unset. Independent plan and code
review approved this test-only change. None of this constitutes live acceptance.
