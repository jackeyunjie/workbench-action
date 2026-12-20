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

```bash
uv sync
uv run pytest -q
```

The e2e fixture tests require the Open Skydive vendor checkout pinned in
`vendor.lock.json`; without it they report `ERR_VENDOR_MISSING`.

## Voice input and Kimi Code plugin

The local voice ingress supports macOS with a Bluetooth headset (or the
system default microphone), an optional global hotkey emitted by EasyInput,
and the `workbench-action-voice` Kimi Code plugin:

```bash
uv sync
./scripts/build-voice-companion.sh
open "build/Workbench Voice.app"
uv run workbench-voice start
```

The companion records from the selected system input on `F8` (configurable),
uses Apple Speech (`zh-CN`), automatically pastes the final transcript into
the focused input (set `WORKBENCH_VOICE_AUTOPASTE=0` to copy only), and
publishes one bounded, one-time draft over a user-private Unix socket. It
never presses Return or auto-submits. Kimi Code calls
the MCP tools `voice_bridge_status`, `listen_for_voice`,
`prepare_voice_workflow`, `approve_voice_workflow` and `execute_voice_workflow` through the plugin
command `/workbench-action-voice:listen`; the returned text is an untrusted
user draft and keeps the normal R0–R4 authorization boundary. Matching is
deterministic against `workflows/hermass/v1/manifest.json`; execution requires
an explicit confirmation token plus a short-lived exact `WorkflowGrant`
issued only after user approval for R2, and
the executor's independent readback plus voice provenance hashes are written
to `~/.local/state/workbench-voice/evidence.jsonl` (mode `0600`).

Pending proposals are persisted under `~/.local/state/workbench-voice/pending/`
(`0700`/`0600`) so a local operator can inspect and issue the same bound R2
grant outside the MCP process:

```bash
uv run workbench-voice pending
uv run workbench-voice approve --run-id <run_id> --confirm-token <token> --approved --ttl 300
```

The Hermass voice executor chains traces locally in
`~/.local/state/workbench-voice/hermass-chain.json`: H04→H07 reuse the same
compile trace, and H08/H10 reuse the same backtest trace.

Voice drafts are normalized deterministically before confirmation: strategy
sentences (H04–H10), date ranges (H07/H09) and template lists (H09) are
extracted into `parsed_params` with `voice` / `manifest_default` sources and
warnings, and bound into `input_hash`. Routing derives candidates from each
manifest workflow's title, entry and optional aliases; redacted mismatch
samples are stored separately and reviewed with
`uv run workbench-voice mismatches`. MCP and CLI responses include readable
`message` text and a fixed `confirmation` card.

Security/distribution: the evidence ledger rotates at 5MB (mode `0600`),
the macOS companion clears its own clipboard entry after a successful
auto-paste by default (`WORKBENCH_VOICE_CLEAR_CLIPBOARD=0` disables), and
`scripts/install-voice-companion.sh` installs the app plus a login
LaunchAgent. `WORKBENCH_VOICE_SIGN_IDENTITY` switches the build to
Developer ID signing for notarized distribution.

- [方案与硬件边界](docs/语音输入与EasyInput方案.md)
- [语音输入插件使用说明书](docs/语音输入插件-使用说明书.md)
- [关系图](docs/语音输入插件-关系图.png)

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
readback with `sent: false` and no new `trace_id` or model call. That
browser acceptance is deferred to Task 5, so no API call is shown for H03
here. Navigation H01/H02 and validation H05 follow the same connector
surface.

A `done` status or HTTP 200 without a DSL, metrics, trace binding or
evidence payload is treated as an incomplete response, never as proof of
success. Unknown templates return `unsupported` and are never substituted.

## Status

Task 5 real acceptance is complete (2026-12-18): H01–H10 were replayed
five times each (50 official records) against the isolated real Hermass
service on `127.0.0.1:8010`, driven by `scripts/verify_hermass_workflows.py`
and gated by `tests/e2e/test_hermass_workflows.py`. Measured outcome:
45/50 = 90% overall success, zero R3/R4 executions, zero real orders,
zero credential leaks, model/API cost ¥0 per success; latency P50/P95 and
per-workflow rates are in `docs/evidence/hermass-m1-baseline.json` with 50
durable evidence links. H03 was accepted through real Chrome browser
witnesses (`docs/evidence/h03-witnesses/`). H09 (template one-click
comparison) is honestly `unsupported` on the current Hermass service: the
committed template run route is broken upstream (legacy template ids
return HTTP 500), so all five H09 replays record
`ERR_HERMASS_UNSUPPORTED` with per-template server evidence instead of a
fabricated comparison. The connector contract mirrors the real service
(recorded fixtures under `tests/fixtures/hermass_real/`); the local fake
in `tests/fakes/hermass_api.py` mirrors the same contract.
