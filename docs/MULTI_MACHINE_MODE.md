# 多机模式（跨设备 · 多设备并行 · 任务派发与分配 · NATS Agent）

> **状态：2026-10-05 定义并记录；2026-10-07 按所有者的决定收口：模式只有一条规则、一个出处（见「零、两个模式」），第六节里
> 会悄悄改变行为的几条已修。**
> **2026-10-19 所有者纠正：「跨设备」只说这台设备自己进不进网络，从不限制智能体。** 本地模式不再拒绝往别的设备下发，
> 「请求打开跨设备」工具删除，任务派发（主脑）只看自己的开关。整体设计见 `docs/CROSS_DEVICE_OVERALL_PLAN.md`。
> 所有者的设计：把「让这台电脑加上别的设备 / 别的机器像一个整体干活」这一整块，作为**一个模块**来看 ——
> 跨设备是前提，多设备并行建立在它之上，再往上是 NATS 上的 Agent（主脑与 worker）和任务的派发与分配。
> 这份文档回答：这个模块**由哪几层组成、一个任务怎么走完、每一层有哪些配置键 / 模块 / 接口、现在哪里不一致**。
> 配置键表由 `python scripts/gen_multi_machine_map.py --write` 从实时登记表生成；其余是 2026-10-05 对着代码查的快照，
> 没有查到的地方明说，没有实测过的地方写「按代码读」。

## 零、两个模式（先看这一节）

系统只有两个模式（`core/system_mode.py`，设置里的 `GALAXY_SYSTEM_MODE`）：

- **本地模式**（`desktop-local`，默认）：这台电脑自己这一整套循环（感知 → 三态 → 桌面动手 → 回答）在本机闭环，电脑不加入设备网络。
  **说的是设备，不是智能体**：智能体照常用云端模型、联网、MCP。
- **跨设备模式**（`desktop-cross-device`）：这台电脑加入跨设备 / 多设备网络，和别的设备一起干活。**本文说的整个多机模式 —— 多设备并行、任务派发与分配、
  主脑、NATS Agent —— 都是跨设备模式里面的功能，不是另一个模式。**

「混合」**不是模式**，是一个请求的走法：请求只在本机做（`local`）、只交给别的设备（`cross_device`）、或本机做一部分同时别的设备也做
（`hybrid`）。这是跨设备模式开了之后系统自动判断的（`resolve_entry_mode`），不用设置；本地模式下一律是 `local`。
另有 `core/hybrid_executor.py` 的「混合执行」（API 直调 → GUI → VLM 三级降级，在**一台设备内部**），与多设备无关，别混。

**「现在是哪个模式」只有一条规则**（`core.system_mode.cross_device_requested`）：`GALAXY_CROSS_DEVICE_ENABLED` 为真，**或**
`GALAXY_SYSTEM_MODE=desktop-cross-device`，任一即是跨设备模式，否则本地模式。`local` / `false` 是出厂默认（`.env.example` 带着、「保存设置」会写），
不是一次选择，盖不过别处明确的选择。网关开关、启动流程、桌面在场、启动自检、`/api/v1/system/mode-status` 都调这一个函数，不再各自推导。
面板上切换模式的只有「跨设备」这一个按钮，它同时写这两个键（`config_bundles.py` 的 `mirrors`），「运行模式」下拉框不再列在面板上。
`GALAXY_NATS_URL` **不参与**：它只说总线在哪；本地模式下把它指向别的机器，启动会说一句「要用别的设备请打开跨设备」，不替人切模式。

**模式说的是这台电脑，从不限制智能体**：中心智能体协调每一台自己加入的设备（手机打开自己的跨设备、手表配对、别的电脑配对），
不看它所在电脑的模式。往别的设备下发的每一个入口（并行 / 单设备命令 REST、命令路由的设备执行桥、网关的 `DeviceRouter`、智能体的 `devices__invoke`、
手机的接管与目标、WebRTC 信令）只看成员资格：在不在名册、在不在线、过不过权限门。以前这些入口在本地模式下一律返回 `cross_device_disabled`，
并教模型去「请求打开跨设备」—— 那把「电脑进不进网络」和「智能体能不能协调」混成了一件事，已全部拆掉
（`tests/test_the_agent_coordinates_members_in_any_mode.py`）。

**电脑的开关还管的**：桌面把自己登记成成员（别的设备与智能体才能用这台电脑）；电脑自己收到的请求要不要整件交给别的设备做（入口判定
`resolve_entry_mode`）；NATS 总线默认、mesh、联邦，以及只对「电脑作为设备」有意义的几个配置项。

**任务派发（`MasterBrain`，原称「主脑」）只看自己的开关**：开了就拉起 NATS、任务派发器、worker 消费循环与 MCP over NATS，与电脑的模式无关。
「主脑」一词只指中心智能体所在的那台设备。

## 一、四层，外加一个共用底座

```
┌──────────────────────────────────────────────────────────────┐
│ 第四层  NATS Agent：主脑（MasterBrain）+ worker + 节点心跳注册      │
├──────────────────────────────────────────────────────────────┤
│ 第三层  任务派发与分配：CommandRouter → 三条执行路径、就绪闸、幂等、续跑 │
├──────────────────────────────────────────────────────────────┤
│ 第二层  多设备并行：设备清单、编队、选择、并行扇出、编排（SwarmCoordinator）│
├──────────────────────────────────────────────────────────────┤
│ 第一层  跨设备：发现、接入、信任、传输                              │
├──────────────────────────────────────────────────────────────┤
│ 共用底座  NATS 消息总线（第一层的设备/在场/能力平面 + 第四层的任务/worker 平面）│
└──────────────────────────────────────────────────────────────┘
```

依赖关系（从下往上）：第二层要第一层通；第三层要前两层；第四层要前两层**和** NATS 总线。
下两层是地基，上两层建立在地基上 —— 这就是所有者说的「后续建立在这两个基础之上」。

| 层 | 一句话 | 现在的开关 |
|---|---|---|
| 第一层 跨设备 | 设备能不能互相找到、认识、传话 | `GALAXY_CROSS_DEVICE_ENABLED`（面板「跨设备」整档按钮的主键）+ 约 60 个细调键 |
| 第二层 多设备并行 | 有哪些设备（各种列表）、怎么编队、怎么同时下发 | **几乎没有开关**：只有 1 个并发上限（默认 8，未登记）；其余是代码里一直在的机制 |
| 共用底座 NATS | 消息总线 | `GALAXY_NATS_ENABLED`、`GALAXY_NATS_URL` |
| 第三层 任务派发与分配 | 一个任务交给谁、走哪条路、怎么防重、重启怎么续 | 几个已内置的保护 + 任务状态落盘（默认开） |
| 第四层 NATS Agent | 任务派发器选 worker、worker 执行并回传 | `GALAXY_MASTER_BRAIN_ENABLED`（默认关；只看它自己，开了拉起 NATS） |

## 二、一个任务怎么走完

1. **入口**：对话、REST（`/api/v1/devices/{id}/command`、`/devices/parallel`、`/devices/cross-device`）等都归一成一个
   `TaskEnvelope`，交给 `CommandRouter.route_envelope()`。**系统级的事都在这里做**：权限（ACL）、生命周期状态、审计、trace。
2. **就绪与目标校验**：`unified_dispatch_readiness_gate`（派发前的唯一权威）、`target_device_validator`、
   `device_participation`（参与度 / 就绪，过滤掉不合格的设备）。
3. **按信封里的 `executor_target_type` 分三条路**（`core/schemas/remote_execution.py`）：

   | 目标类型 | 走哪 | 说明 |
   |---|---|---|
   | `local` | `_execute_command()` | 在本机运行时直接执行 |
   | `android_device` / `node_service` | `_route_cross_device_envelope()` → 网关 `DeviceRouter` | 经设备网关（WebSocket / AIP）下发到手机、手表、别的电脑或内部服务节点。**跨设备 / 多设备并行走这条** |
   | `go_worker` | `_route_worker_envelope()` → `MasterBrain` | 经 NATS 派给 worker。**主脑 / NATS Agent 走这条**；主脑没开时直接返回 `WORKER_DISPATCH_UNAVAILABLE` |

4. **多设备并行**：
   - `POST /api/v1/devices/parallel` 把一批命令归一成一个顶层信封，`CommandRouter` 扇出成每台设备一个子信封；
   - `DeviceRouter`（规范的唯一分发器）**有界并发**下发（`GALAXY_MULTI_DEVICE_DISPATCH_LIMIT`，默认 8），每一路一个子 span；
   - `SwarmCoordinator`（多设备编排层，在 CommandRouter 之上）先用 `DeviceScoringEngine` 选设备、生成 `OrchestrationPlan`，
     再并发分发；目标是实体设备时强制两步走：先 `agent_deploy`（推 `AgentManifest`）、成功后再 `agent_execute`。
5. **主脑这条路**（`go_worker`）：`MasterBrain.dispatch_task` → ACL 校验 → 选 worker（显式指定 > 按负载 / 设备类型匹配）→
   发 `task dispatch` 到 NATS → worker 执行（`core.node_invocation.invoke_node`）→ `task result` 回到主脑 → 回流。
6. **防重与续跑**：`durable_dispatch_idempotency`（落盘的派发幂等，崩溃前已派发的不二次触发副作用）；
   任务图检查点（`GALAXY_DURABLE_EXEC`，默认开，落 `GALAXY_DATA_DIR`），重启后只重派没做完的。
7. **结果**：`cross_device_result_surface` 收口，`multi_device_truth_convergence` 收敛真相；没收口的进隔离队列
   （`/api/v1/results/isolated`）。

## 三、NATS 这一层具体是什么

- **总线**：`core/nats_bus.py` 的 `NATSBus`（JetStream）。内置 `nats-server` 由 `core/nats_server.py` 拉起；连不上时**降级成进程内总线**
  （同进程 publish / subscribe 语义保留，没有网络）。
- **八条流**（`core/nats_subjects.py`，主题与流的唯一定义处）：`GALAXY_TASKS`、`GALAXY_MCP`、`GALAXY_EVENTS`、`GALAXY_DEVICE`、
  `GALAXY_CAPABILITY`、`GALAXY_PRESENCE`、`GALAXY_AUDIT`、`GALAXY_COORDINATION`（mesh / signals / webrtc / ack）。主题平面：task、device、presence、capability、audit、workers（旧）、mcp。
  **task 主题单数（规范面）与复数（既有运转面）并存**，订阅侧两个都订。
- **Agent 有两种**：外部的 Go worker；本仓的 Python `WorkerRuntime`（订阅 `galaxy.tasks.dispatch.{worker_id}` → 规范执行器 → 回传）。
  内部节点用 `NodeHeartbeatSender` 以 worker 身份注册并定期心跳（`galaxy.workers.register` / `heartbeat`）。
- **主脑 `MasterBrain`**：worker 拓扑（注册 / 心跳 / 剔除）、任务派发、负载均衡、可选 Temporal 工作流、缩放监控；
  状态落盘（`GALAXY_MASTER_BRAIN_STATE_PATH`）。
- **启动**：`GALAXY_MASTER_BRAIN_ENABLED` 一开，启动序列做三件事 —— ① 起 `MasterBrain`（连 NATS、订阅结果与 worker 生命周期）；
  ② 起 worker 消费循环；③ 订阅「MCP over NATS」的网关一端（`galaxy.mcp.calls`）。全部 best-effort，失败不阻断单机启动；
  默认关时整段跳过。**运行中**还可以在面板 Mesh 区手动启停 worker（`GET /api/v1/mesh/worker`、`POST /api/v1/mesh/worker/toggle`），不用重启。
- **执行端怎么被用到**（`core/nats_dispatch_bridge.py`）：智能体的设备工具里写 `worker:<名字>` 或 `worker:any` → `CommandRouter.route_envelope(go_worker)` → 任务派发器 → NATS。
  原来的第二套派发 `NATSExecutor` 2026-12-24 删除。
- **凭据**（`core/nats_access.py`）：中心与每台执行端各一份，执行端的在配对批准时发、移除时收回，只能领自己的活。

## 四、配置键（实时登记表 + 代码里读到的环境变量）

「登记」= 在 `CONFIG_SCHEMA` 里；**未登记**的只能改 `.env` / 环境变量，面板「全部设置」里根本没有。
「生效」写**重启**的，是从读取位置核实过「改了要重启才生效」的（见 `core/routes/config_restart.py`）。
「整档按钮」是面板底部的整档开关认领了它（`core/routes/config_bundles.py`）。

<!-- tables:start -->
### 第一层 跨设备（通路：能发现、能认识、能传话）

**总闸与运行模式**

| 键 | 默认 | 登记 | 面板 | 整档按钮 | 生效 |
|---|---|---|---|---|---|
| `GALAXY_CROSS_DEVICE_ENABLED` | 关 | 是 | 留在面板 | 跨设备 | 重启 |
| `GALAXY_SYSTEM_MODE` | desktop-local | 是 | 不列（内部调参） | 跨设备 | 重启 |

**发现与接入**

| 键 | 默认 | 登记 | 面板 | 整档按钮 | 生效 |
|---|---|---|---|---|---|
| `GALAXY_LAN_DISCOVERY` | 开 | 是 | 内置 | — | 重启 |
| `GALAXY_LAN_DISCOVERY_TYPES` | 空 | 是 | 内置 | — |  |
| `GALAXY_MDNS` | 开 | 是 | 内置 | — | 重启 |
| `GALAXY_ONBOARDING_ENABLED` | 开 | 是 | 内置 | — |  |
| `GALAXY_ONBOARDING_AUTO` | none | 是 | 全部设置 | — |  |
| `GALAXY_ONBOARDING_SSDP` | 开 | 是 | 内置 | — |  |
| `GALAXY_ONBOARDING_BLUETOOTH` | 开 | 是 | 内置 | — |  |
| `GALAXY_ONBOARDING_CAN` | 开 | 是 | 内置 | — |  |
| `GALAXY_ONBOARDING_SERIAL` | 开 | 是 | 内置 | — |  |
| `GALAXY_ONBOARDING_CAN_LISTEN_S` | 1.0 | 是 | 对话里调 | — |  |
| `GALAXY_ONBOARDING_SCAN_INTERVAL_S` | 60 | 是 | 对话里调 | — |  |
| `GALAXY_ONBOARDING_STATE_DIR` | 空 | 是 | 内置 | — |  |
| `GALAXY_MESH_DISCOVERY_TIMEOUT` | 2.0 | 是 | 对话里调 | 跨设备 |  |
| `GALAXY_MESH_NODE_ID` | gateway | 是 | 不列（内部调参） | 跨设备 |  |
| `GALAXY_MESH_PORT` | 19422 | 是 | 不列（内部调参） | 跨设备 |  |
| `GALAXY_DEVICE_NAME` | 空 | 是 | 跨设备模式下才列 | 跨设备 |  |
| `GALAXY_DEVICE_TYPE` | 空 | 是 | 内置 | 跨设备 |  |

**信任与准入**

| 键 | 默认 | 登记 | 面板 | 整档按钮 | 生效 |
|---|---|---|---|---|---|
| `GALAXY_REQUIRE_DEVICE_APPROVAL` | 关 | 是 | 运维 | — |  |
| `GALAXY_PEER_DEFAULT_TRUST` | ask | 是 | 全部设置 | — |  |
| `GALAXY_PEER_TRUST_PATH` | 空 | 是 | 内置 | — |  |
| `GALAXY_MESH_SECRET` | 空 | 是 | 跨设备模式下才列 | 跨设备 |  |

**传输通道（不含 NATS）**

| 键 | 默认 | 登记 | 面板 | 整档按钮 | 生效 |
|---|---|---|---|---|---|
| `GALAXY_TS_FUNNEL` | 关 | 是 | 留在面板 | — | 重启 |
| `GALAXY_TS_ADVERTISE_RELAY` | 开 | 是 | 内置 | — |  |
| `GALAXY_TAILSCALE_CHECK_INTERVAL` | 30 | 是 | 对话里调 | — |  |
| `GALAXY_TAILSCALE_ENABLED` | 关 | 是 | 运维 | — |  |
| `GALAXY_TAILSCALE_HOST` | 空 | 是 | 全部设置 | — |  |
| `GALAXY_TAILSCALE_TAG` | 空 | 是 | 全部设置 | — |  |
| `GALAXY_HEADSCALE_URL` | 空 | 是 | 全部设置 | — |  |
| `GALAXY_HEADSCALE_API_KEY` | 空 | 是 | 全部设置 | — |  |
| `GALAXY_HEADSCALE_USER` | galaxy | 是 | 全部设置 | — |  |
| `GALAXY_HEADSCALE_AUTOJOIN` | 开 | 是 | 内置 | — |  |
| `GALAXY_TURN_URLS` | 空 | 是 | 全部设置 | — |  |
| `GALAXY_TURN_USERNAME` | 空 | 是 | 全部设置 | — |  |
| `GALAXY_TURN_CREDENTIAL` | 空 | 是 | 全部设置 | — |  |
| `GALAXY_SIGNALING_TIMEOUT_S` | 空 | 是 | 对话里调 | — |  |
| `GALAXY_ENABLE_WEBRTC_DATA_CHANNEL` | 关 | 是 | 留在面板 | — | 重启 |
| `GALAXY_WEBRTC_TASK_READY_TIMEOUT_S` | 15 | 是 | 不列（内部调参） | — |  |
| `GALAXY_USE_GATEWAY_FOR_WEBRTC` | 开 | 是 | 内置 | — |  |
| `GALAXY_TRANSPORT_ADAPTIVE` | 开 | 是 | 内置 | — |  |
| `GALAXY_TRANSPORT_BULK_BYTES` | 65536 | 是 | 对话里调 | — |  |
| `GALAXY_TRANSPORT_PRIORITY` | 空 | 是 | 跨设备模式下才列 | — |  |
| `GALAXY_AIP_TCP_PORT` | 19421 | 是 | 不列（内部调参） | — |  |
| `GALAXY_AIP_UDP_PORT` | 19422 | 是 | 不列（内部调参） | — |  |
| `GALAXY_ANDROID_WS_ENABLED` | 关 | 是 | 运维 | — |  |
| `ANDROID_DEVICE_SNAPSHOT_TTL_SECONDS` | 90 | 是 | 对话里调 | — |  |
| `ANDROID_DEVICE_STATE_STORE_PATH` | 空 | 是 | 内置 | — |  |

**别的设备 / 实例 / 家居接入**

| 键 | 默认 | 登记 | 面板 | 整档按钮 | 生效 |
|---|---|---|---|---|---|
| `GALAXY_REMOTE_DESKTOP` | 关 | 是 | 留在面板 | — | 重启 |
| `GALAXY_VNC_PORT` | 5900 | 是 | 内置 | — |  |
| `GALAXY_VNC_CMD` | 空 | 是 | 内置 | — |  |
| `FEDERATION_ENABLED` | 关 | 是 | 留在面板 | 跨设备 | 重启 |
| `FEDERATION_PEERS` | 空 | 是 | 跨设备模式下才列 | 跨设备 |  |
| `FEDERATION_LOCAL_HOST` | 空 | 是 | 跨设备模式下才列 | 跨设备 |  |
| `FEDERATION_HEARTBEAT_INTERVAL` | 15 | 是 | 对话里调 | 跨设备 |  |
| `FEDERATION_INSTANCE_ID` | 空 | 是 | 不列（内部调参） | 跨设备 |  |
| `FEDERATION_MIN_HEARTBEAT_INTERVAL` | 5 | 是 | 不列（内部调参） | 跨设备 |  |
| `FEDERATION_OFFLINE_THRESHOLD` | 3 | 是 | 不列（内部调参） | 跨设备 |  |
| `GALAXY_HA_BRIDGE` | 开 | 是 | 内置 | — |  |
| `HOME_ASSISTANT_URL` | 空 | 是 | 全部设置 | — |  |
| `HOME_ASSISTANT_TOKEN` | 空 | 是 | 全部设置 | — |  |


### 第二层 多设备并行（设备清单、编队、并行）

**并行与健康**

| 键 | 默认 | 登记 | 面板 | 整档按钮 | 生效 |
|---|---|---|---|---|---|
| `GALAXY_MULTI_DEVICE_DISPATCH_LIMIT` | 8 | 是 | 不列（内部调参） | — |  |
| `GALAXY_NODE_HEALTH_RETRIES` | 空 | 是 | 对话里调 | — |  |
| `GALAXY_SLO_HEARTBEAT_WINDOW` | 200 | 是 | 对话里调 | — |  |


### 共用底座 NATS 消息总线（第一层的设备 / 在场 / 能力平面，第四层的任务 / worker 平面都走它）

**总线**

| 键 | 默认 | 登记 | 面板 | 整档按钮 | 生效 |
|---|---|---|---|---|---|
| `GALAXY_NATS_ENABLED` | 开 | 是 | 并进按钮 | 跨设备（成员） | 重启 |
| `GALAXY_NATS_URL` | 空 | 是 | 跨设备模式下才列 | 跨设备 |  |
| `GALAXY_FABRIC_STRICT` | 关 | 是 | 运维 | 跨设备 |  |


### 第三层 任务派发与分配

**派发**

| 键 | 默认 | 登记 | 面板 | 整档按钮 | 生效 |
|---|---|---|---|---|---|
| `GALAXY_DISPATCH_IDEMPOTENCY` | 开 | 是 | 内置 | — |  |
| `GALAXY_CANONICAL_DISPATCH_AUTHORITY_MODE` | strict | 是 | 内置 | — |  |
| `GALAXY_DURABLE_EXEC` | 开 | 是 | 内置 | — | 重启 |


### 第四层 NATS Agent（主脑与 worker）

**主脑与 worker**

| 键 | 默认 | 登记 | 面板 | 整档按钮 | 生效 |
|---|---|---|---|---|---|
| `GALAXY_MASTER_BRAIN_ENABLED` | 关 | 是 | 留在面板 | 跨设备 | 重启 |
| `GALAXY_MASTER_BRAIN_STATE_PATH` | 空 | 是 | 内置 | 跨设备 |  |
| `GALAXY_MASTER_BRAIN_SCALING_REEVAL_INTERVAL_S` | 15 | 是 | 对话里调 | 跨设备 |  |
| `GALAXY_WORKER_ID` | 空 | 是 | 不列（内部调参） | — |  |
| `GALAXY_WORKER_VERSION` | 1.0.0 | 是 | 不列（内部调参） | — |  |
| `GALAXY_HEARTBEAT_INTERVAL` | 10 | 是 | 对话里调 | 跨设备 |  |

共 76 个键，其中 **0** 个未登记。
<!-- tables:end -->

## 五、模块、接口、面板入口

**模块**

- 第一层 跨设备：`galaxy_gateway/cross_device_switch.py`（网关的唯一开关）、`core/system_mode.py`（运行模式权威）、`core/system_orchestrator.py`（启动时解析模式）、
  `core/desktop_presence_runtime.py`（桌面在场的跨设备模式）、`core/android_mode_gate_policy.py`；发现与接入 `core/lan_discovery.py`、`core/device_onboarding/`、`core/mesh/`、`core/mesh_coordinator.py`；
  信任与准入 `core/peer_trust.py`、`core/participant_admission.py`、`core/capability_token.py`；传输 `core/aip_transport.py`、`core/tailscale_manager.py`、`core/headscale_join.py`、
  `core/proxy_relay.py`、`galaxy_gateway/smart_transport_router.py`、`galaxy_gateway/webrtc_proxy.py`；别的实例与设备 `core/galaxy_federation.py`、`core/remote_desktop.py`、`core/ha_bridge.py`。
- 第二层 多设备并行：设备清单 `core/device_registry.py`、`core/unified/device_manager.py`（UDM，设备状态的权威）、`core/device_pool_manager.py`（调度 / 健康 / 权重）；
  编队与选择 `core/device_formation/`、`core/device_selection/`、`core/cross_device_policy/`、`core/device_readiness.py`、`core/device_participation.py`、`core/mesh_participation_summary.py`、
  `core/network_topology_runtime.py`；编排 `core/swarm_coordinator.py`、`galaxy_gateway/cross_device_coordinator.py`、`galaxy_gateway/wake_router.py`（唤醒排名）；
  内部服务节点 `nodes/Node_71_MultiDeviceCoordination`。
- 共用底座：`core/nats_bus.py`、`core/nats_subjects.py`、`core/nats_server.py`、`core/nats_posture.py`、`core/aip_v3_nats_adapter.py`、`galaxy_gateway/gateway_nats_adapter.py`、`core/mesh_nats_fusion.py`。
- 第三层 任务派发与分配：`core/command_router.py`、`galaxy_gateway/device_router.py`、`core/unified_dispatch_readiness_gate.py`、`core/canonical_task_dispatch_chain.py`、
  `core/canonical_dispatch_slot_authority.py`、`core/durable_dispatch_idempotency.py`、`core/task_graph_runtime.py`、`core/task_graph_checkpoint.py`、`core/task_graph_resume_dispatch.py`、
  `core/cross_device_execution_chain.py`、`core/cross_device_dispatch_boundary.py`、`core/cross_device_result_surface.py`、`core/multi_device_*`（治理、真相收敛、控制完整性、runtime harness）。
- 第四层 NATS Agent：`core/master_brain.py`、`core/worker_runtime.py`、`core/nats_heartbeat.py`、`core/device_worker_convergence.py`、`core/temporal_workflows.py`、`core/mcp_gateway.py`、`core/acl.py`。

**接口**

| 层 | 接口 |
|---|---|
| 第一层 | `/api/v1/pair/*`（配对、信任、对端、tailnet）、`/api/v1/participants/*`、`/api/v1/devices/register`、`/devices/discover`、`/devices/discover-active`、`/api/v1/federation/*`、`/api/remote-desktop/status`、`/enable`、`/disable` |
| 第二层 | `/api/v1/devices`、`/devices/{id}`、`/devices/{id}/telemetry`、`/devices/parallel`、`/api/v1/mesh/send`、`/mesh/peers`、`/mesh/topology`、`/mesh/stats`、`/mesh/probe` |
| 第三层 | `/api/v1/devices/{id}/command`、`/devices/cross-device`、`/devices/parallel`、`/api/v1/results/isolated` |
| 第四层 | `/api/v1/mesh/worker`、`/api/v1/mesh/worker/toggle`、可观测接口里的主脑 / worker 拓扑 |

**面板入口**：底部「跨设备」整档按钮（主键 `GALAXY_CROSS_DEVICE_ENABLED`，唯一成员是消息总线；局域网发现 / mDNS / 设备接入平面不再跟着它）；
「全部设置」里单列的有主脑、联邦、WebRTC 数据通道、Tailscale Funnel、远程桌面、模型下载镜像，加一批数值 / 文本键；
Mesh 区的 worker 启停与对端清单；设备清单走面板 feed（WebSocket 推送）。

**已有的相关文档**：`CROSS_DEVICE_CONTROL_PLANE_ARCHITECTURE.md`（第一、二层的九层控制面）、`CROSS_DEVICE_EXECUTION_CHAIN.md`、`CROSS_DEVICE_ROLE_ROUTING_POLICY.md`、
`DEVICE_FORMATION_AND_MULTI_DEVICE_GROUPS.md`、`NATS_CONTROL_PLANE.md`、`MESH_MEMBERSHIP_CONTRACT.md`、`MULTI_DEVICE_ARCHITECTURE_ANALYSIS.md`、`MULTI_DEVICE_RUNTIME_MATURITY.md`。

## 六、查出来的不一致和风险

**已修（2026-10-07）**

1. ~~点一次「保存设置」，下次启动运行模式会被推成跨设备。~~ 原因：`GALAXY_NATS_URL` 登记默认非空（`nats://localhost:4222`），保存写进 `.env`，启动序列又把
   「该地址非空」当成跨设备信号；而且就算登记默认改空，内嵌 NATS 起来后进程自己也会设这个变量，下次保存又写回。现在：登记默认改空，**启动流程不再用地址判模式**
   （模式只看 `cross_device_requested`），地址指向别的机器而没开跨设备时只是说出来。
2. ~~7 个数字 / 取值的登记默认与代码默认不一致。~~ 实际核对是 **6 个**（`GALAXY_HEADSCALE_USER` 代码写的是 `getenv(…, "").strip() or "galaxy"`，有效默认就是 `galaxy`，与登记一致，是清点时记错）。
   已对齐到代码：

   | 键 | 登记（原） | 登记（现）= 代码 |
   |---|---|---|
   | `GALAXY_MASTER_BRAIN_SCALING_REEVAL_INTERVAL_S` | 300 | 15 |
   | `GALAXY_HEARTBEAT_INTERVAL` | 5 | 10 |
   | `ANDROID_DEVICE_SNAPSHOT_TTL_SECONDS` | 300 | 90 |
   | `FEDERATION_HEARTBEAT_INTERVAL` | 10 | 15 |
   | `GALAXY_SLO_HEARTBEAT_WINDOW`（单位是「条」，不是秒） | 60 | 200 |
   | `GALAXY_TAILSCALE_CHECK_INTERVAL` | 60 | 30 |

   `tests/test_multi_machine_registry_defaults_match_the_code.py` 从读取点的源码里读默认值，与登记表逐个核对。
3. ~~核心的 `/devices/parallel`、`/devices/cross-device` 与 `CommandRouter` 没查跨设备开关。~~ **这一条曾被我误判成「下层已经拦了、不需要查」，真机实测推翻了它**：
   起真服务器、用真的设备客户端（`device_client`，真 WebSocket，真配对）连上两台设备，本地模式下 `/devices/parallel` 把命令送到了两台设备并执行 ——
   并行拆出的每台设备走命令路由的设备执行桥（`_command_node_executor`），直接 `send_to_device`；网关 `DeviceRouter` 只在「分析出要跨设备」与多设备协同两处查开关，
   显式指定一台目标的单设备下发（`dispatch_task`）也不查。现在 **五处入口统一拒绝**（`core.system_mode.cross_device_refusal`，错误码与网关同为 `cross_device_disabled`，并告诉人 / 模型怎么办）：
   `DeviceRouter.dispatch_task`、命令路由的设备执行桥、`POST /api/v1/devices/{id}/command`、智能体的 `devices__invoke`（讲 AIP 的设备；桥接的智能家居与驱动节点不在此列）、
   以及它们的上游 `/devices/parallel`、`/devices/cross-device`（经前两处）。`go_worker` 路径在主脑没起时返回 `WORKER_DISPATCH_UNAVAILABLE`。
   按钮一翻，下一条命令即放行（网关路由随时读开关，不用重启）。`tests/test_local_mode_does_not_reach_other_devices.py`、`test_local_mode_never_sends_commands_to_other_devices.py`、
   `test_master_brain_runs_only_in_cross_device_mode.py` 钉住。
   **2026-10-19 推翻**：所有者纠正 —— 电脑的「跨设备」只管电脑自己，这五处拒绝本身就是错的（把已经自己加入的手机、手表、电脑也挡在外面），
   已全部拆掉，改由成员资格把关；上面三个测试文件随之删除 / 改写为 `tests/test_the_agent_coordinates_members_in_any_mode.py`。
4. ~~`galaxy_gateway/cross_device_switch.py` 文件开头的说明过期（写「默认开」）。~~ 已改成实际行为（缺省关、读 `cross_device_requested`）。
5. ~~「多设备总开关」叫法不一、主脑不检查跨设备开关。~~ 曾改成「主脑要在跨设备模式里才起」；**2026-10-19 推翻**：任务派发（原称主脑）是智能体的工具，只看它自己的开关。
6. ~~`GALAXY_NATS_EXECUTOR_FALLBACK` 登记成 `sync / async / reject` 三选一，代码只把它当开关读（选 `reject` 实际是开着回退）。~~ 现在 `reject`（以及 `false` / `0`）真的不退回、`sync`（以及 `true` / 空）退回本机执行；
   登记表只留代码分得清的两项（`sync`、`reject`）。`NATSExecutor` 本身仍没有被装成命令路由的执行器（只有可观测接口会读它的统计），这是产品决定，没有动。
   **2026-12-24**：`NATSExecutor` 和这两个键一并删除。
7. ~~主脑状态文件缺省落在系统临时目录。~~ 现在缺省落 `$GALAXY_DATA_DIR/galaxy_master_brain_state.json`（`core/master_brain_state.py`；显式的 `GALAXY_MASTER_BRAIN_STATE_PATH` 仍优先）。
   旧位置（系统临时目录）的文件不再读取。
   `tests/test_the_two_leftover_multi_machine_defects_stay_fixed.py` 钉住这两条。

**这一轮（真机日志之后）也修掉的**

8. ~~**「NATS 缺省开不开」三处各说各话**。~~ 现在只有一个判据 `core.system_mode.nats_wanted()`：`GALAXY_NATS_ENABLED` 写了就听它的，
   没写就跟着模式走（跨设备模式起、本地模式不起；显式写了 `GALAXY_NATS_URL` 也算要用）。启动流程第 2 阶段、启动器的 `start_nats`、
   `nats_server.nats_disabled_by_config`、总线 `connect`、启动自检都调它；登记表里的 `true` 只是「跨设备按钮开着时它该是什么」，
   「保存设置」与 `.env.example` 都不再把它钉进 `.env`（有人手写的照旧保留）。本地模式启动横幅不再先说「不用总线」又在几十秒后冒出「✓ 消息总线」。
   `tests/test_pr_system_mode_config.py`、`test_nats_control_plane.py`、`test_env_file_carries_no_untouched_hidden_switches.py` 钉住。
9. ~~`CROSS_DEVICE_CONTROL_PLANE_ARCHITECTURE.md` 第 6 层写的 `core/cross_device_candidates.py` 全仓不存在。~~ 文档已改成实际的
   `core/device_selection/canonical_device_selector.py`（`select_cross_device_candidates` / `select_orchestration_candidates`）。
   （`docs/DUAL_REPO_*` 与 `FOLLOWUP_IMPLEMENTATION_ROADMAP.md` 里还留着同一个旧名字，它们是历史审计快照，不改。）
10. ~~18 个相关环境变量只在代码里读、没登记。~~ 现在登记在 `core/routes/config_schema_multimachine.py`（默认都抄自代码实际用的值）：
    联邦 3、TURN / STUN 3、Tailscale 3、传输优先级、WebRTC 与可选传输通道 6、mesh 节点号与端口 2、`GALAXY_MULTI_DEVICE_DISPATCH_LIMIT`、
    worker 的 id 与版本（其中旧多设备层与旧 WebRTC 直连那两个开关已随代码删除）。用户真要为「连不上」去填的（TURN 账号与凭据、STUN、Tailscale 主机与标签、传输优先级）列在面板「网络与端口」，
    内部调参与逃生口式的开关只登记不列。`GALAXY_TURN_CREDENTIAL` 以前不会被当成密钥（`classify_key` 不认 `_CREDENTIAL` 后缀），现在认，走本机密钥库、不明文进 `.env`。
11. ~~「跨设备」整档按钮的 `owns` 里有 `NODE_*_URL`。~~ 已去掉：它们是**本机**各节点微服务的 localhost 地址，只用本机时一样要用；
    算跨设备的话，改个本机端口会让「跨设备」按钮亮起「n 项改过」。
12. ~~`NATSExecutor` 没有被装成命令路由的执行器。~~ 仍然**不**把它装成**通用**执行器（那会让每条命令先绕 NATS 一圈）；但「目标是主脑名下一台活着的、只挂在 NATS 上的 worker」
    这种目标，命令路由的设备执行桥此前回「Target … not found」，现在经 `core/nats_dispatch_bridge.py` 交给 `NATSExecutor`（跨设备模式里才问；worker 心跳超时的照旧按没找到处理，不等 30 秒超时）。
    `GALAXY_NATS_EXECUTOR_FALLBACK` / `_TIMEOUT` 两个键于是有了真读者。`tests/test_a_nats_only_worker_can_be_commanded.py` 钉住。
    **2026-12-24**：真 NATS 上跑出来这条路领不到活、结果也对不上，整个删掉；指向执行端的命令直接走任务派发器（见 `docs/SYSTEM_STATUS.md` 6.52）。
13. ~~`POST /api/v1/devices/{id}/command` 回「命令已发送」，设备却什么也没做。~~ 真机式实测里查到的：REST 发的是 AIP v3 的 `CONTROL_COMMAND`，
    而 `device_client` 只认命令路由那种 `type=command` —— 前者被当成「未处理的消息类型」丢掉。现在两种形状都执行、都回 `command_result`，
    命令路由发出的消息也带上 `command_id`（设备回的结果靠它对上号）。`tests/test_device_client_plugins.py` 钉住。

**还在、没有动的**

14. **`GALAXY_DURABLE_EXEC` 的代码说明写着「只在跨设备分布式编排下才有意义」**，现在已默认开（所有者的决定）；它在这个模块里属于第三层（重启后重派没做完的任务）。
15. **网关给客户端报的传输顺序用的词是 `tailscale / intranet / internet`**（`galaxy_gateway/api/config.py`，与模式无关），而本机的传输顺序用 `lan / internet`
    （`core/system_mode.py`，随模式变）。两边的词和默认都不同；动网关那份会牵动安卓端读到的字段，需要先对齐客户端，所以没有动，只在这里记下。

## 七、怎么组成一个按钮（所有者的决定）

所有者的口径（2026-10-19 起）：**「跨设备」只说这台设备自己进不进网络；智能体协调所有已加入的设备，不看任何模式。**

- 面板上切换的只有「跨设备」这一个按钮：关 = 本地模式，开 = 跨设备模式；它写主键、唯一成员（NATS 总线）和模式名；
- 任务派发（原称主脑）是默认关的 opt-in（拉起常驻的派发器与 worker 有花费），独立一个开关，**只看它自己**；
- 第二、三层（多设备并行、任务派发与分配）本来就没有开关，也**不跟着**电脑的模式走 —— 看成员资格；
- 不再有「模型请求打开跨设备」：智能体不去开模式。
