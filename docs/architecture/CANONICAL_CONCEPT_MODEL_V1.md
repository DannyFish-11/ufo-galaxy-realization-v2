# Canonical Concept Model v1 (Cross-Repo Baseline)

This artifact defines a single canonical concept model shared by:

- `dannyfish-11/ufo-galaxy-realization-v2`
- `dannyfish-11/ufo-galaxy-android`

## Canonical concepts

| Concept | Canonical meaning | Compatibility notes |
|---|---|---|
| participant | Real runtime/system execution actor. | Legacy `node_id` may still appear in compatibility contracts. |
| device | Registered endpoint identity and capability carrier. | Device identity is distinct from participant/runtime identity. |
| runtime | Executable host/process attached to a participant/device. | Runtime attachment has its own session semantics. |
| capability | Ability surface reported/derived for readiness and routing. | Capability does not define participant identity. |
| conversation session | Conversation/history continuity context. | Legacy `session_id` is often this in chat/control payloads. |
| runtime attachment session | Attach/reconnect continuity context for runtime truth. | Legacy `runtime_session_id` / `attached_session_id` map here. |
| delegation transfer session | Ownership transfer/handoff lifecycle context. | Legacy transfer/handoff session keys map here. |
| posture | Source runtime participation posture (`control_only`, `join_runtime`). | Input to dispatch/truth gating. |
| coordination role | Participant role in coordination (`controller`, `participant`, `observer`, ...). | Preserved across cross-device routing/merge surfaces. |

## Required disambiguation rules

1. `node` in graph/topology/task-model modules means graph abstraction, not runtime participant.
2. New runtime/control surfaces should prefer `participant` naming for real actors.
3. Bare `session` is non-canonical for new surfaces; pick one explicit session class.
4. Existing flows remain compatible through aliases/mappings; no runtime behavior change is required in this baseline PR.

## Canonical participant model (primary abstraction)

设备在系统里的位置只有一套分类:中心主体 / 有界相对主体 / 成员 / 被接入设备 / 只观测设备,见
`docs/architecture/DEVICE_ONBOARDING_PLANE_V1.md` 第 2 节与 `core/device_onboarding/taxonomy.py` 的 `DevicePosition`。
原来的 `core.schemas.ugcp.shared.ParticipantModel`(参与者类型 / 运行时层级 / 自主级别)没有任何生产代码使用,已删除。

## Cross-plane boundary contract index

`core.truth_projection_boundary` now exposes `build_plane_boundary_contracts()` as
an explicit, machine-readable index of responsibilities for the participant,
device, session, capability, and execution planes.  Each contract lists:

- canonical truth-owner surfaces
- projection/read-model surfaces
- synchronization/mapping surfaces
- compatibility-only surfaces

This keeps cross-plane responsibility boundaries discoverable directly from code
without changing runtime behavior.
