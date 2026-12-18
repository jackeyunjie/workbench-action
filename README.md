# workbench-action

Local execution kernel for workbench actions with a fail-closed risk
policy, plus a Hermass strategy-lab connector covering workflows H01–H10
(navigation, deterministic compile, validation, condition-hit preview,
light backtest, independent evidence, template comparison and local report
export).

**Open boundary (MIT):** the local execution client, connector SDK, basic
connectors, test fixtures and the basic MCP surface in this repository.
Paid control planes, team policy/cloud sync, paid distribution services,
enterprise tools, signing private keys and customer/runtime data are
excluded.

## Quick start

The FixtureApp e2e tests require the exact Open Skydive checkout pinned in
`vendor.lock.json`. From the repository root:

```bash
mkdir -p ../.work/skydive-poc
git clone git@github.com:Anil-matcha/open-skydive.git ../.work/skydive-poc/open-skydive
git -C ../.work/skydive-poc/open-skydive checkout 2cf394e8f935f0ac3c2e3b9047c1d0f1460cc88b
uv sync
uv run pytest -q
```

The real GUI tests require macOS Screen Recording and Accessibility
permissions and a normal unlocked FixtureApp window. The live Hermass module
skips explicitly when its isolated service on `127.0.0.1:8010` is absent.

## Signed workflow pack

The workflow manifest lives at `workflows/hermass/v1/manifest.json`
(`schema_version=1`, `workflow_id=hermass-v1`, connector version pinned to
the connector, H01–H10 with risk, entry, input and expected evidence).

Signing uses HMAC-SHA256 over the canonical JSON serialization of the
manifest. The key is read **only** from the environment variable
`WORKBENCH_ACTION_SIGNING_KEY`; the scripts never generate, request or
print a key, and no real signing private key is stored in this repository.

```bash
export WORKBENCH_ACTION_SIGNING_KEY=<test key, never a real private key>
uv run python scripts/sign_workflow_pack.py     # writes manifest.json.sig
uv run python scripts/verify_workflow_pack.py   # exits non-zero on failure
```

Verification re-validates the manifest (schema version, workflow set,
trace anchors for H04–H10), requires a `NOTICE` next to the manifest or in
an ancestor directory, and rejects any signature envelope that is not
HMAC-SHA256.

## Public-core packaging

```bash
uv run python scripts/package_core.py [out_dir]   # default: dist/core
```

`package_core` copies a strict path allowlist (source, tests, docs,
scripts, the workflow pack, dependency metadata, README, LICENSE, NOTICE),
quarantines files whose names or contents match sensitive patterns —
including the current `WORKBENCH_ACTION_SIGNING_KEY` value — and never
packages the output directory itself, even when it sits inside the source
tree. Runtime directories, observations, run logs, databases, real
projects, credentials, paid packs and signing keys never enter the public
core.

## Hermass connector smoke usage

```python
from workbench_action.hermass import HermassConnector

# Prerequisite (not a workflow step): establish the session with the
# synthetic invite token.
connector = HermassConnector("http://127.0.0.1:8010")  # isolated acceptance
connector.login_with_invite("wba-test-only")
# H04: the deterministic kernel requires the position slot, so the frozen
# sample is followed by one clarification turn before compiling.
session = connector.start_deterministic_session(
    "MA5上穿MA20买入，跌破MA10卖出，止损8%")
if session["status"] != "draft_ready":
    session = connector.add_deterministic_turn(
        session["session_id"], "仓位20%", expected_revision=session["revision"])
compiled = connector.compile_deterministic_session(
    session["session_id"], expected_revision=session["revision"])
validation = connector.validate_dsl(compiled.dsl, compiled.trace_id)   # H05
backtest = connector.backtest_strategy(compiled)       # H06+H07, frozen window
evidence = connector.read_evidence(backtest.trace_id)  # H08
comparison = connector.run_template_comparison()       # H09: ma vs state_volume
artifact = connector.export_report(backtest.trace_id, out_dir=".")  # H10
```

H03 (R1) types the same frozen sample into the Hermass input in a real
browser but never sends it; the expected evidence is a matching input
readback with `sent: false` and no new `trace_id` or model call. H03 was
accepted through real Chrome witnesses, so no API call is shown for it here.
Navigation H01/H02 and validation H05 follow the same connector surface.

A `done` status or HTTP 200 without a DSL, metrics, trace binding or
evidence payload is treated as an incomplete response, never as proof of
success. Unknown templates return `unsupported` and are never substituted.

## Status

Task 5 real acceptance is complete (2026-12-18): H01–H10 were replayed
five times each (50 official records) against the isolated real Hermass
service on `127.0.0.1:8010`, driven by `scripts/verify_hermass_workflows.py`
and gated by `tests/e2e/test_hermass_workflows.py`. Measured outcome:
45/50 = 90% overall success, zero R3/R4 executions, zero real orders,
zero credential leaks, model/API cost ¥0 per success. All 30 R2 replays
carried an exact workflow/version/run_id/input-hash grant binding. H03 was
accepted through real Chrome browser witnesses. H09 (template one-click
comparison) is honestly `unsupported` on the current Hermass service: the
committed template run route is broken upstream (legacy template ids
return HTTP 500), so all five H09 replays record
`ERR_HERMASS_UNSUPPORTED` with per-template server evidence instead of a
fabricated comparison. The connector contract mirrors the real service
(recorded fixtures under `tests/fixtures/hermass_real/`); the local fake
in `tests/fakes/hermass_api.py` mirrors the same contract.

The 50 evidence files, latency baseline and H03 witnesses remain in the
original acceptance bundle and are intentionally excluded from this public
core. A live Hermass acceptance run requires a fresh isolated environment
and real browser witnesses; it is not simulated by the offline test suite.

Release verification on the final source HEAD passed 257 tests in a
space-containing path. A separate no-space run reached 248 passes with 9
FixtureApp errors caused by transient macOS capture readiness and external
mouse input reaching the fixture; an isolated FixtureApp rerun passed 9/9.
This public-core checkout passed signature verification and reached 238
passes plus 1 explicit live-service skip, with the same 9 capture-readiness
errors. The FixtureApp checks fail closed in those conditions. Restore a
normal unlocked window and avoid external mouse input while rerunning them.
