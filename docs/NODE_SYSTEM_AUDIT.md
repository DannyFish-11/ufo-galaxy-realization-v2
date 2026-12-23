# Galaxy Node-System Audit Report

> Generated: 2026-12-23T09:08:09Z
> Authority: `scripts/node_audit.py` — canonical repository governance engine (PR-2)

## Summary Counts

| Metric | Count |
|--------|-------|
| Total nodes audited | **124** |
| Runnable nodes (has main.py + ≥100 lines) | 123 |
| Orchestrated nodes (in node_dependencies.json) | 123 |
| Stub nodes (main.py < 100 lines) | 1 |

## Recommended Actions

| Action | Count | Meaning |
|--------|-------|---------|
| **keep** | 118 | Healthy, orchestrated, no issues |
| **repair** | 1 | Valuable role; fix config/impl before use |
| **archive** | 2 | Non-trivial but not orchestrated; preserve |
| **delete** | 3 | Placeholder/stub/duplicate with no unique value |

## Failure Summary by Category

| Category | Failing | Warning |
|----------|---------|---------|
| Source completeness (main.py / fusion_entry.py / README.md) | 0 | 0 |
| Syntax safety (py_compile check) | 0 | 0 |
| Packaging (Dockerfile / requirements.txt) | 0 | 0 |
| Registry governance (node_dependencies.json + policy) | 0 | 0 |
| Runtime contract (health / status endpoint) | 0 | 0 |
| Hygiene (no runtime artifacts) | 0 | 0 |

## Config Drift

### Nodes in `node_dependencies.json` but NOT on disk
_None — config and disk are in sync for this direction._

### Nodes on disk but NOT in `node_dependencies.json`
_None._

### Nodes missing `main.py`
_None — all nominal nodes have a main.py._

### Reserved (placeholder) nodes
- `Node_28_Reserved`
- `Node_29_Reserved`
- `Node_30_Reserved`
- `Node_31_Reserved`
- `Node_32_Reserved`

### Duplicate role nodes
- MediaGen: Node_125_MediaGen, Node_128_MediaGen
- MemorySystem: Node_100_MemorySystem, Node_80_MemorySystem
- Reserved: Node_28_Reserved, Node_29_Reserved, Node_30_Reserved, Node_31_Reserved, Node_32_Reserved

### Numbering gaps
Missing node numbers: [37, 38, 41, 42, 48, 77, 129]

## Port Conflicts
_No port conflicts detected across registry entries._

## Nodes with Hygiene Violations
_No hygiene violations detected._

## Nodes with Missing Required Artifacts

Nodes missing one or more of: `main.py`, `fusion_entry.py`, `README.md`

_All nodes have the required source artifacts._

## Nodes with Syntax Errors
_No syntax errors detected._

## Packaging Coverage

> **Canonical source of truth:** `scripts/node_audit.py` — `tools/check_node_packaging.sh` is a thin companion that defers to this report.

### Nodes Missing `Dockerfile`

_All nodes have a `Dockerfile`._

### Nodes Missing `requirements.txt`

_All nodes have a `requirements.txt`._

### Packaging Summary by Policy Class

| Policy Class | Total | Full Coverage | Missing Dockerfile | Missing requirements.txt |
|-------------|-------|--------------|-------------------|--------------------------|
| `active` | 90 | 90 | 0 | 0 |
| `optional` | 28 | 28 | 0 | 0 |
| `skip` | 6 | 6 | 0 | 0 |

## Optional-Node Governance (PR-8)

> **Optional nodes** are a deliberate governance state: registered in
> `node_dependencies.json` with `startup_policy: optional`, started if
> available (startup failure does not abort the system), and on a tracked
> path to promotion to `active`.

### Optional-Node Counts

| Category | Count |
|----------|-------|
| Total optional nodes | **28** |
| Baseline: **pass** (all optional-baseline checks green) | 28 |
| Baseline: **partial** (some checks warn) | 0 |
| Baseline: **fail** (one or more checks failing) | 0 |
| Promotion gap: **ready** (all active-grade checks pass) | 28 |
| Promotion gap: **near_ready** (≤1 gap to active) | 0 |
| Promotion gap: **not_ready** (≥2 gaps to active) | 0 |

### Optional-Baseline Minimum Requirements

An optional node must satisfy the following to be considered well-governed:

| Check | Requirement |
|-------|-------------|
| `registry_present` | Entry in `node_dependencies.json` with `startup_policy: optional` |
| `has_main_py` | `main.py` exists |
| `has_fusion_entry` | `fusion_entry.py` exists |
| `syntax_ok` | `main.py` / `fusion_entry.py` pass `py_compile` |
| `has_readme` | `README.md` exists (describability requirement) |
| `hygiene_clean` | No runtime-artifact violations in node root |

### Optional-Node Baseline Status

| Node | Baseline | Promotion | reg | main | fusion | syn | readme | hyg | docker | req | health | status |
|------|----------|-----------|-----|------|--------|-----|--------|-----|--------|-----|--------|--------|
| `Node_107_FunctionCalling` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_108_MetaCognition` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_109_ProactiveSensing` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_114_DocumentIntelligence` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_115_PluginManager` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_116_ExternalToolWrapper` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_117_OpenCode` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_118_NodeFactory` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_119_BenchmarkEval` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_120_File` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_121_Web` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_122_Shell` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_124_LinuxDesktopAuto` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_60_ReinforcementLearning` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_63_FuzzyLogicEngine` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_70_AutonomousLearning` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_71_MultiDeviceCoordination` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_75_DataPipeline` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_76_AlertManager` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_78_DataValidator` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_86_SpeechProcessor` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_87_ImageAnalysis` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_88_WorkflowEngine` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_89_APIGateway` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_93_VideoProcessor` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_94_AudioAnalysis` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_98_MultimodalFusion` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_99_EmbeddingService` | **pass** | ready | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |

**Baseline column key:** ✓=pass · ✗=fail · ~=warn · ?=unknown

**Promotion columns** (docker, req, health, status) show gaps that must be
closed before a node is eligible for `optional → active` promotion.

### Promotion-Ready Optional Nodes

These nodes meet all active-grade promotion-gap checks and may be candidates
for `optional → active` promotion after governance review:

- `Node_107_FunctionCalling`
- `Node_108_MetaCognition`
- `Node_109_ProactiveSensing`
- `Node_114_DocumentIntelligence`
- `Node_115_PluginManager`
- `Node_116_ExternalToolWrapper`
- `Node_117_OpenCode`
- `Node_118_NodeFactory`
- `Node_119_BenchmarkEval`
- `Node_120_File`
- `Node_121_Web`
- `Node_122_Shell`
- `Node_124_LinuxDesktopAuto`
- `Node_60_ReinforcementLearning`
- `Node_63_FuzzyLogicEngine`
- `Node_70_AutonomousLearning`
- `Node_71_MultiDeviceCoordination`
- `Node_75_DataPipeline`
- `Node_76_AlertManager`
- `Node_78_DataValidator`
- `Node_86_SpeechProcessor`
- `Node_87_ImageAnalysis`
- `Node_88_WorkflowEngine`
- `Node_89_APIGateway`
- `Node_93_VideoProcessor`
- `Node_94_AudioAnalysis`
- `Node_98_MultimodalFusion`
- `Node_99_EmbeddingService`

### Optional Nodes with Baseline Gaps

These nodes have at least one failing optional-baseline check and need
remediation before they can be considered well-governed optional nodes:

_All optional nodes meet the optional baseline._

## Node Inventory

| Node | Lines | Group | Port | Policy | Tier | Action | src | syn | pkg | reg | rt | hyg |
|------|-------|-------|------|--------|------|--------|-----|-----|-----|-----|----|-----|
| `Node_00_StateMachine` | 490 | core | 8000 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_01_OneAPI` | 822 | core | 7995 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_02_Tasker` | 355 | core | 8002 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_03_SecretVault` | 423 | core | 8003 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_04_Router` | 491 | core | 8004 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_05_Auth` | 420 | core | 8005 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_06_Filesystem` | 410 | core | 8006 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_07_Git` | 383 | core | 8007 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_08_Fetch` | 214 | core | 8008 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_09_Sandbox` | 528 | core | 7996 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_100_MemorySystem` | 740 | academic | 8100 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_101_CodeEngine` | 457 | academic | 8101 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_102_DebugOptimize` | 482 | academic | 8102 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_103_KnowledgeGraph` | 600 | academic | 8103 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_104_AgentCPM` | 801 | academic | 8104 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_105_UnifiedKnowledgeBase` | 622 | academic | 8105 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_106_GitHubFlow` | 551 | academic | 8106 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_107_FunctionCalling` | 497 | development | 8107 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_108_MetaCognition` | 661 | academic | 8108 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_109_ProactiveSensing` | 620 | academic | 8109 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_10_Slack` | 248 | development | 8010 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_110_SmartOrchestrator` | 730 | core | 7997 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_111_ContextManager` | 620 | core | 7998 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_112_SelfHealing` | 1207 | core | 7999 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_113_AndroidVLM` | 333 | enhancement | 8113 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_114_DocumentIntelligence` | 300 | development | 8114 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_115_PluginManager` | 354 | development | 8115 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_116_ExternalToolWrapper` | 582 | development | 8116 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_117_OpenCode` | 506 | development | 8117 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_118_NodeFactory` | 637 | development | 8118 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_119_BenchmarkEval` | 427 | development | 8119 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_11_GitHub` | 313 | development | 8011 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_120_File` | 937 | development | 8120 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_121_Web` | 568 | development | 8121 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_122_Shell` | 866 | development | 8122 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_123_Calendar` | 252 | development | 8123 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_124_LinuxDesktopAuto` | 314 | extended | 8124 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_125_MediaGen` | 539 | extended | 8125 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_126_AgentSwarm` | 769 | extended | 8126 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_127_BambuLab` | 183 | extended | 8127 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_128_MediaGen` | 333 | extended | 8128 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_12_Postgres` | 258 | development | 8012 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_130_AutonomousCoding` | 96 | development | 8130 | skip | stub | **repair** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_13_SQLite` | 236 | development | 8013 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_14_FFmpeg` | 287 | development | 8014 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_15_OCR` | 248 | development | 8015 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_16_Email` | 211 | development | 8016 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_17_EdgeTTS` | 155 | development | 8017 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_18_DeepL` | 238 | development | 8018 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_19_Crypto` | 302 | development | 8019 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_20_Qdrant` | 281 | development | 8020 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_21_Notion` | 359 | development | 8021 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_22_BraveSearch` | 225 | development | 8022 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_23_Time` | 229 | development | 9000 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_24_Weather` | 292 | development | 8024 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_25_GoogleSearch` | 391 | development | 8025 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_26_Discord` | 256 | tools | 8023 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_27_SmartHome` | 417 | tools | 8027 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_28_Reserved` | 259 | development | 8028 | skip | orchestrated | **archive** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_29_Reserved` | 268 | development | 8029 | skip | orchestrated | **archive** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_30_Reserved` | 134 | development | 8030 | skip | orchestrated | **delete** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_31_Reserved` | 134 | extended | 8031 | skip | orchestrated | **delete** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_32_Reserved` | 134 | extended | 8032 | skip | orchestrated | **delete** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_33_ADB` | 634 | extended | 8033 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_34_Scrcpy` | 380 | extended | 8034 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_35_AppleScript` | 143 | extended | 8035 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_36_UIAWindows` | 802 | extended | 8036 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_39_SSH` | 198 | extended | 8039 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_40_SFTP` | 208 | extended | 8040 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_43_MAVLink` | 176 | extended | 8043 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_44_NFC` | 169 | extended | 8044 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_45_DesktopAuto` | 682 | extended | 8045 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_46_Camera` | 202 | extended | 8046 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_47_Audio` | 236 | extended | 8047 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_49_OctoPrint` | 445 | extended | 8049 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_50_Transformer` | 305 | extended | 8050 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_51_QuantumDispatcher` | 650 | extended | 8051 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_52_QiskitSimulator` | 642 | extended | 8052 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_53_GraphLogic` | 354 | extended | 8053 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_54_SymbolicMath` | 786 | extended | 8054 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_55_MultiModal` | 224 | extended | 8055 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_56_Planning` | 209 | extended | 9002 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_57_QuantumCloud` | 191 | extended | 8057 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_58_ModelRouter` | 1117 | extended | 8058 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_59_CausalInference` | 155 | extended | 8059 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_60_ReinforcementLearning` | 332 | academic | 8060 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_61_GeometricReasoning` | 172 | extended | 8061 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_62_ProbabilisticProgramming` | 157 | extended | 8062 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_63_FuzzyLogicEngine` | 410 | academic | 8063 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_64_Telemetry` | 830 | extended | 8064 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_65_LoggerCentral` | 669 | extended | 8065 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_66_ConfigManager` | 407 | extended | 8066 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_67_HealthMonitor` | 693 | extended | 8067 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_68_Security` | 445 | extended | 8068 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_69_BackupRestore` | 836 | extended | 8069 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_70_AutonomousLearning` | 541 | academic | 8070 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_71_MultiDeviceCoordination` | 871 | extended | 8071 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_72_KnowledgeBase` | 422 | extended | 8072 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_73_Learning` | 529 | extended | 8073 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_74_DigitalTwin` | 484 | extended | 8074 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_75_DataPipeline` | 363 | extended | 8075 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_76_AlertManager` | 396 | extended | 8076 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_78_DataValidator` | 314 | extended | 8078 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_79_LocalLLM` | 830 | extended | 8079 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_80_MemorySystem` | 1047 | extended | 8080 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_81_Orchestrator` | 708 | academic | 8081 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_82_NetworkGuard` | 459 | academic | 8082 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_83_NewsAggregator` | 482 | academic | 8083 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_84_StockTracker` | 488 | academic | 8084 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_85_PromptLibrary` | 610 | academic | 8085 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_86_SpeechProcessor` | 650 | extended | 8086 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_87_ImageAnalysis` | 565 | extended | 8087 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_88_WorkflowEngine` | 614 | extended | 8088 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_89_APIGateway` | 568 | extended | 8089 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_90_MultimodalVision` | 611 | academic | 8090 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_91_MultimodalAgent` | 431 | academic | 8091 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_92_AutoControl` | 335 | academic | 8092 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_93_VideoProcessor` | 380 | extended | 8093 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_94_AudioAnalysis` | 471 | extended | 8094 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_95_WebRTC_Receiver` | 690 | academic | 8095 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_96_SmartTransportRouter` | 443 | academic | 8096 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_97_AcademicSearch` | 592 | academic | 8097 | active | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_98_MultimodalFusion` | 332 | extended | 8098 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `Node_99_EmbeddingService` | 334 | extended | 8099 | optional | orchestrated | **keep** | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |

**Column key:** src=source_completeness · syn=syntax_safety · pkg=packaging · reg=registry_governance · rt=runtime_contract · hyg=hygiene
**Icon key:** ✓=pass · ~=warn · ✗=fail · ?=unknown

---
*This report is generated by `scripts/node_audit.py` (canonical governance engine). Re-run after node changes to refresh.*