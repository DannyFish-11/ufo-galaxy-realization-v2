# Changelog

All notable changes to Galaxy are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

## [Unreleased]

### Changed (2026-12-23)

- One loop for chat and tasks: no model call to classify the message, no generated agent config, no self-review
  by default (`GALAXY_AGENT_REFLECTION=1` turns it back on). Teams run only when asked for.
- What is sent to the model is assembled in one place (`core/agent/turn.py`); anything that changes per turn goes
  last, so the provider's prefix cache hits. Rarely used tools are fetched on demand with `tools__find`.
- Memory is on disk by default: notes in `<data>/memory/MEMORY.md`, past conversation in `<data>/memory/recall.db`
  (SQLite FTS5). An existing chroma library is carried over once and left untouched.
- Dropping `<data>/skills/<name>/SKILL.md` or editing `<data>/mcp.json` takes effect on the next sentence.
- Screen watching no longer floods the network when the model is in the cloud: it looks by itself at most every five
  minutes, pictures are shrunk to 1568 px, and recent keyframes go along only when the question is about them. The
  consent dialog now says where the pictures go.
- Startup starts only what is used: node processes, local models, containers and port 8766 are on demand.

- Computer use looks at the screen itself after each step has settled, converts coordinates to the real screen, asks
  once per task, and the overlay folds away while the mouse and keyboard are moving.
- Realtime voice speaks the current OpenAI, Gemini Live and StepFun protocols, plays at the provider's sample rate,
  shows words as they are heard, reconnects, stops within a second of being talked over, and moves the island and the
  pet. The desktop follows the talk, not the connection: it no longer stays dimmed while nobody is speaking.

### Removed (2026-12-23)

- Microsoft UFO: the vendored source (`external/microsoft_ufo`, incomplete, never loadable), its desktop backend,
  the old facade `core/microsoft_ufo_integration.py`, `nodes/Node_36_UIAWindows/ufo_deep_integration.py`,
  `enhancements/bridges/` and the `fusion/` client that extended it. The startup service key is now
  `desktop_automation`. Windows control-level automation is this repository's own UIA backend.

### Removed (2026-11-02)

- Legacy device WebSocket entrypoints `/ws/android/{device_id}`, `/ws/android` and `/ws/ufo3/{device_id}`
  (and `GALAXY_ENABLE_LEGACY_PROTOCOLS`, which only gated `/ws/ufo3`). The Android and Wear OS apps never
  connected to them in their full histories; every device uses `/ws/device/{device_id}`. Config discovery
  hands out only that path (`ws_paths_compat` is kept as an empty list). Guarded by
  `tests/test_retired_device_ingress_stays_retired.py`.

Open pull requests pending review / merge:

- **PR-S1** – Protocol Single Source of Truth (v3-only): `galaxy_gateway/protocol/aip_v3.py`
  is now the sole canonical protocol definition. Direct imports of `aip_protocol_v2` are
  blocked at import-time; all message types previously in `ExtendedMessageType` (Phases 1–5)
  are promoted into `MessageType` in v3. Legacy inputs are still accepted via
  `galaxy_gateway/protocol/compat.py` (normalised → v3 `AIPMessage`). A new CI job
  (`v3-protocol-guard`) and unit test (`tests/test_v3_protocol_guard.py`) enforce no
  residual v2 references in source code.

- **PR-S5** – Schema / 文档更新 (v3 JSON Schemas + documentation hardening):
  - Added `galaxy_gateway/protocol/schemas/` with JSON Schema (Draft 2020-12) files for all
    five primary AIP v3 message types: `device_register`, `heartbeat`, `capability_report`,
    `task_assign`, and `command_result`, plus a shared `aip_envelope` base schema.
  - `capability_report` schema enforces the three v3-required fields: `platform`,
    `supported_actions` (non-empty array), and `version` (pattern `^3\.`).
  - All schemas reject `version` values below `"3.0"` (pattern `^3\.`) so they describe
    the **post-compat** canonical v3 objects that handlers receive; legacy clients must pass
    through `galaxy_gateway/protocol/compat.parse_message_compat()` first.
  - `docs/ANDROID_PROTOCOL_ALIGNMENT.md` updated: new Section 10 "JSON Schema 参考与 v3
    Payload 示例" documents schema file index, v3 required fields table, full payload
    examples for all five types, the legacy→v3 auto-conversion flow diagram, and how to run
    the schema validation test suite.
  - Added `tests/test_v3_schemas.py`: 50 test cases covering schema load, embedded-example
    validation (positive), and rejection of missing required fields (negative).
  - Compat layer (`compat.py`) is unchanged; docs clarify it is the single entry point for
    legacy inputs and that business fields (`platform`, `supported_actions`) are **not**
    back-filled by compat.

- **PR #4** – Wire `/ws/android` to `android_bridge`: integrates the Android stack with the
  V2 backend, enabling end-to-end AIP v3.0 message flow between the Android client and the server.
- **PR #5** – Remove Android client duplication: canonical Android source moved to
  [DannyFish-11/galaxy-android](https://github.com/DannyFish-11/galaxy-android);
  Kotlin/Gradle files removed from this repository.

---

## [v2.0] – Milestone: Core Infrastructure + Autonomous Loops + Android Bridge

### Added – PR #1: Initial nodes and project structure
- Core node implementations: Tasker, Auth, SecretVault, Filesystem, databases, tools,
  search, and more
- Base `core/` framework with async task execution and LLM routing

### Added – PR #2: Capability registry and discovery
- `core/capability_manager.py` — OpenClaw-style central capability index
- Capability registration at node startup with status tracking (online / offline / error)
- Persistent storage in `config/capabilities.json`
- Discovery API: query by name, category, node ID, or keyword

### Added – PR #3: Connection manager with heartbeat and auto-reconnect
- `core/connection_manager.py` — stable connection manager (Sunflower-style)
- Automatic heartbeat with configurable interval and exponential back-off reconnect
- Real-time health monitoring and fault recovery

### Added – PR #6: Self-heal loop (Loop 1 — Self-Heal → Code-Fix → Verify)
- `Node_112_SelfHealing` — anomaly detection and automated diagnosis
- `AutoFixer._code_fix()` calls `AutonomousCoder.generate_and_execute()` for sandboxed repairs
- `FixAction.CODE_FIX` keyword-driven action routing; optional `psutil` import

### Added – PR #7: Learning loop (Loop 2 — Learn → Weight Update → Routing)
- `LearningOptimizer` — extracts performance insights from execution history
- `AutonomousPlanner.update_decision_weights()` adjusts routing strategy weights
- Feedback loop: learn → update weights → optimised routing on next invocation

### Added – PR #8: Auto-expand loop (Loop 3 — Capability Gap → Deploy New Node)
- `AutonomousCoder._deploy_as_node()` — generates new node code to fill detected gaps
- Auto-registers new nodes in `NodeFactory` and `CapabilityManager`
- Capability index updated immediately so new nodes are available for routing

### Added – PR #9: Android bridge and AIP v3.0 protocol alignment
- `galaxy_gateway/android_bridge.py` — full WebSocket bridge for Android ↔ Server
- AIP v3.0 message types: `device_register`, `heartbeat`, `task_result`,
  `capability_report`, `diagnostics_payload`, `vision_request`
- `MessageBuilder` factory methods for all server → device responses
  (`register_ack`, `heartbeat_ack`, `capability_report_ack`, `diagnostics_payload_ack`,
  `vision_result`, etc.)

### Added – PR #10: Dashboard (Vue 3 + FastAPI)
- `dashboard/` — real-time monitoring and management UI
- Node health, capability browser, and device list panels

### Added – PR #11: `Node_113_AndroidVLM` + vision integration
- Android screenshot → `VisionPipeline` analysis → `task_assign` reply
- `MessageBuilder.vision_result()` factory method for vision responses
