# Galaxy — Compatibility Toggles Reference

This document lists all legacy/optional features and their environment variable toggles.
All legacy features are **disabled by default** and require explicit opt-in.

---

## Core Toggles

| Environment Variable                  | Default  | Description                                                                          |
|---------------------------------------|----------|--------------------------------------------------------------------------------------|
| `GALAXY_NATS_URL`                     | `nats://localhost:4222` | NATS server URL. **Required.** Startup fails if NATS is unreachable. |
| `GALAXY_NATS_PORT`                    | `4222`   | NATS port (used by startup scripts when GALAXY_NATS_URL is not set)                  |
| `GALAXY_MASTER_BRAIN_ENABLED`         | `false`  | Enable MasterBrain cloud-side orchestrator                                            |

---

## MasterBrain Orchestrator

**Variable:** `GALAXY_MASTER_BRAIN_ENABLED`

**Default:** `false` (disabled)

**Purpose:** Enables the cloud-side MasterBrain task orchestrator which uses NATS
to distribute tasks across worker nodes.

**How to enable:**
```bash
export GALAXY_MASTER_BRAIN_ENABLED=true
bash start.sh
```

---

## Gateway Legacy Entry Points

**Default:** Disabled (HTTP 404 / connection refused)

The following legacy WebSocket paths are disabled by default:
- `/ws/ufo3` — Legacy UFO v3 WebSocket (**retired 2026-11-02**, together with `/ws/android/{device_id}` and `/ws/android`)
- `/ws/legacy` — Legacy protocol bridge

These are managed in `galaxy_gateway/app.py`. There is currently no env var toggle;
re-enabling them requires code changes and is not recommended.

---

## NATS (Required, not optional)

NATS is **not** a toggleable feature — it is the internal scheduling mainline and
is **required for startup**. There is no fallback or "noop" mode.

If NATS is unavailable:
- `start.sh` / `start.bat` will exit with an error and print instructions
- `unified_launcher.py` will raise `SystemExit` with a clear message
- `galaxy_gateway/app.py` will raise `RuntimeError` on startup

---

## Summary

| Feature                     | Toggle Variable                        | Default  | Safe to Enable? |
|-----------------------------|----------------------------------------|----------|-----------------|
| NATS (scheduling mainline)  | N/A (required)                         | required | N/A             |
| MasterBrain orchestrator    | `GALAXY_MASTER_BRAIN_ENABLED`          | OFF      | ✅ Yes           |
| Gateway legacy WS paths     | Code change required                   | OFF      | ⚠️ Not recommended |

---

See also:
- [DEPLOYMENT_COMPLETE.md](DEPLOYMENT_COMPLETE.md) — Full deployment instructions
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md) — Common errors and fixes
- [ACCEPTANCE_CHECKLIST.md](ACCEPTANCE_CHECKLIST.md) — Verification checklist
