# enhancements/ — LEGACY TRANSITION DIRECTORY

> **Status: TRANSITIONAL** (classified PR-8-layout)
>
> Role: `TRANSITIONAL`

`enhancements/` is a **transitional directory** containing enhancement overlays,
bridges, and adapter modules that were developed alongside the core system.

## Current state

On 2026-12-23 everything that was superseded or never ran was deleted. What is left:

| Path | Status |
|------|--------|
| `coding/` | used by Node_130 and `core/self_improvement.py` |
| `reasoning/autonomous_coder.py` | used by Node_112 SelfHealing |
| `git/`, `orchestration/` | **not wired** — kept until the owner decides |

## Active Windows direction

The canonical Windows-facing runtime assets are:

- `core/desktop_presence_runtime.py` — `DesktopPresenceRuntime` (tri-state lifecycle)
- `electron/renderer/panel/` — canonical desktop surface（React 面板；此前的 `windows_client/status_board_v2/` 已随面板收敛删除）
- `windows_client/autonomy/` — active Windows automation layer

## What this directory must NOT do

- Must not define the primary desktop interaction philosophy
- Must not maintain a parallel source of truth for system state
- Must not be treated as the canonical replacement for `core/`
- Code that was **hard-disabled** before and is deleted now must not come back
  (`scripts/check_legacy_regression.py` fails CI if it does)

## Migration guidance

New enhancement logic should be integrated directly into `core/` rather than
added here.  If a sub-module in `enhancements/` has proven stable and canonical,
it should be promoted into `core/` and this directory entry updated accordingly.

## Authority references

- `core/repo_layout_registry.py` — classifies `enhancements/` as `TRANSITIONAL`
- `core/ui_surface_authority.py` — surface authority registry
- `core/orchestration_authority/legacy_paths.py` — legacy path entries
- `docs/REPO_LAYOUT.md` — full repository layout overview
