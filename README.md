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
`prepare_voice_workflow`, `approve_voice_workflow` and `execute_voice_workflow` (single step), plus `prepare_voice_plan`, `approve_voice_plan` and `execute_voice_plan` (2-6 step pre-bound plans with fail-stop and R3/R4 exclusion) through the plugin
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

### Local video generation domain (`video-v1`)

In addition to `workflows/hermass/v1/manifest.json` (`H01`–`H10`), the voice
service loads `workflows/video/v1/manifest.json` (`video-v1`, `V01`–`V05`) by
default when both files are present (explicit `manifest_path` still loads only
one pack). Video workflows run entirely on loopback Phosphene
(`http://127.0.0.1:8930`, LTX-2.5 t2v and Qwen3-TTS preset voices only, never
`voice_consent`) plus local FFmpeg/Pillow, and verify every artifact with
independent `ffprobe` + SHA-256 readback:

- `V01` engine health (R1), `V02` LTX text-to-video (R2), `V03` narration
  speech (R2), `V04` narration + subtitle MP4 (R2), `V05` external publishing
  (R3 `manual_takeover`, never auto-submitted).
- `MultiPackExecutor` dispatches by `workflow.workflow_key`; `VoiceWorkflowService`
  also falls back to `MultiPackExecutor` when no executor is injected, so the
  local CLI works out of the box. `prepare_voice_workflow` accepts optional
  `workflow_id` and plugin MCP `toolTimeoutMs` is 900000 for multi-minute renders.
- Local usage without opening Kimi Code:

```bash
uv run workbench-voice video-status
uv run workbench-voice run --workflow V04 --yes "一句话口播文案，本地直接出字幕成片。"
uv run workbench-voice start        # if F8 command bridge is not running yet
uv run workbench-voice daemon start # F8 voice -> native macOS confirm dialog (default Cancel)
uv run workbench-voice daemon stop  # do not run daemon and /workbench-action-voice:listen together
```

Additional voice UX helpers (Python-only, companion binary untouched):
- Spoken workflow IDs (`V零二`, `v2`, `V二`, `H零四`) match `V02`/`H04` with
  alphanumeric word boundaries; bare-id video commands fall back to the default
  prompt with a warning instead of using the command itself as the scene prompt.
- `scripts/sync-domain-vocabulary.py` builds `vibe-coding` / `video-gen` / `quant`
  hotword packs plus manifest titles/aliases with priority
  existing → packs → titles → aliases and a 200-term cap (matching Swift
  `VoiceVocabulary.maxEntries`), `.bak` backups, Hex vocabulary sync, and
  `--add-replacement "错词=>正词"` merges into `replacements.txt` (re-read by the
  companion on every transcription, effective without restarting). Use Chinese
  homophone pairs only in replacements; English casing belongs to Hex hints.
- CLI `daemon` executes confirmed jobs in a single-worker serial background queue
  so listening continues for the next utterance; finished artifacts are revealed
  in Finder (`--no-reveal` or `WORKBENCH_VOICE_REVEAL_ARTIFACT=0` disables, `--sync`
  restores blocking mode), and shutdown/`close()` waits for queued jobs.

- [本地视频生成使用说明书](docs/视频生成领域扩展-使用说明书.md)
- [视频生成关系图](docs/视频生成领域扩展-关系图.png)

## Local meeting speaker diarization and cited summaries (`workbench-meeting`)

`src/workbench_action/meeting/` adds a private meeting store and CLI for AISI
boards. Audio/video files are converted to 16 kHz mono WAV, transcribed with
speaker diarization via Voxt's bundled loopback MOSS server binary and the
official `OpenMOSS-Team/MOSS-Transcribe-Diarize` checkpoint at Voxt-pinned
revision (`704aa4a9c304e8520be88901e0d1960158ef5b15` under
`~/.local/share/aisi-meetings/models/moss-native-pinned`), and read from SSE
`transcript.text.done` events. Default summaries and optional user-chosen LLM
summaries enforce real `segment_indices` citations (`rejected_citations` for
dropped invalid refs; `cloud_llm_used` flag for non-loopback LLM URLs).

The AISI bridge opens `aisi_board.db` strictly read-only (`mode=ro` +
`query_only=ON`) to map `S01`/`S02` labels to real seat codes (or custom guest
names, with manual correction). It never writes AISI's ledger or official
`minutes` tables; exports produce watermarked candidate Markdown, JSONL, and an
AISI candidate archive bundle with SHA-256 manifests. Failed transcriptions
keep the WAV on disk for `retry`. Private store directories are `0700` and files
`0600`.

```bash
uv run workbench-meeting status
uv run workbench-meeting aisi-seats
uv run workbench-meeting ingest meeting.m4a --title "Weekly board"
uv run workbench-meeting map-speaker --meeting <id> --label S01 --seat-code H-CHAIR
uv run workbench-meeting export --meeting <id> --out ./meeting-export
```

- [AISI 会议能力使用说明书](docs/AISI会议能力-使用说明书.md)
- [AISI 会议能力关系图](docs/AISI会议能力-关系图.png)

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

## AISI decision follow-up dashboard

Generate a read-only projection of official AISI conclusions, action items,
minutes and reviews. AISI remains the only source of truth; candidate summaries
and candidate actions never become official decisions through this command.

```bash
uv run workbench-meeting decision-dashboard \
  --aisi-db /path/to/aisi_board.db \
  --as-of 2026-12-23 \
  --out ./AISI幕僚长复盘.html \
  --json-out ./decision-cases.json
```

The HTML is standalone and contains no scripts or remote resources. Both files
are written as `0600`; newly created parent directories use `0700`. The command
never starts a server, opens a browser or modifies the AISI source database.
