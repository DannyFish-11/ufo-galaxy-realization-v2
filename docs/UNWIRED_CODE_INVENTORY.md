# 未接线与不可达代码：到底是些什么东西（2026-09-28）

> 所有者的要求：**先确认清楚是些什么东西，再决定删还是接。** 本文只做清点。
> 本轮没有因为这份清单删掉或接上任何一行代码 —— 下文「随本轮任务顺带处理的」一节列出的，
> 是别的任务（会话迁移、配置写入合并）本来就要动、顺手接上的，每一处都写明了。
>
> 复测命令：
> - `python scripts/unwired_inventory.py --write` —— 刷新本文末尾的生成段（分类表 + 去处清单 + 逐文件清单）
> - `python scripts/unwired_inventory.py --check` —— 去处表（`config/unwired_placement.json`）与当前清单是否一一对得上
> - `python scripts/check_wiring.py --all` —— 原始名单（判据写在该脚本的模块说明里）
> - `python scripts/check_reachability.py --list` —— 从真实入口不可达的模块

> **2026-12-23 更新**：整块的旧代码已经删掉，现在剩 323 个函数 + 2 个不可达模块。第 1–7 节的数字是 2026-09-28 清点时的，
> 最新名单看文末的生成段。

## 1. 这 755 条是什么

**判据**（`scripts/check_wiring.py`）：`core/`、`galaxy_gateway/`、`nodes/`、`launcher/` 下名字不以 `_` 开头的
函数/方法，在全仓**除 `tests/` 以外**找不到任何按名字的引用，也不在豁免清单里。

所以它不是「755 个没接上的功能」，而是 **755 个没有生产调用方的公开函数/方法**：

| 事实 | 数 |
|---|---|
| 类方法 / 模块函数 | 486 / 269 |
| 分布在多少个文件 | 359 |
| 只有测试在引用（写了、测了、没接） | 500 |
| 全仓连测试都没引用 | 255 |
| 所在模块本身从入口不可达 | 4（都在下面两个不可达模块里） |

按**名字表明的角色**分（脚本用前缀/后缀做的初筛，不是逐条人工判定）：

| 角色 | 条数 | 这类没人调用意味着什么 |
|---|---|---|
| 动作/变更（record/set/register/route/send/persist…） | 335 | **该动作从没在生产里发生过**。最可能是「能力写了没生效」 |
| 只读查询（get/list/…_snapshot/…_summary） | 129 | 对象的查询面没人读；通常无害，但有时说明对应的观测面没做 |
| 计算/构造（build/derive/decide/normalize…） | 112 | 算法写了没用上；有的已被别的实现取代 |
| 判定谓词（is_/has_/can_/requires_…） | 106 | 同上 |
| 测试复位钩子（reset_/clear_/…_for_testing） | 34 | 基本都是给测试用的，本就不该有生产调用方 |
| 序列化/转换（to_/from_/as_） | 27 | 对象 API 面，无害 |
| 事件回调（on_*） | 12 | **回调写了但没挂到任何事件源上** —— 事件发生时它不会被叫 |

真正意味着「某项能力没生效」的，主要是**动作/变更 + 事件回调这 347 条**；其中连测试都没有的 159 条
（152 + 7）最像真死代码。其余四类多是对象的 API 面。

## 2. 按用途说：这 755 个函数到底是干什么的

上一节是按**名字**分的（查询还是动作）。这一节按**它属于系统的哪一块、原本是要干什么**分，
依据是每个函数自己写的说明（755 个里 701 个写了）和所在模块的说明。逐个函数的原文说明在文末生成段里。

「有测试」= 只有测试在调它；「没测试」= 全仓连测试都没引用。

| 用途 | 个数 | 有测试 / 没测试 | 一句话 |
|---|---:|---|---|
| 设备与节点：注册、发现、连接、通信、传输 | 109 | 43 / 66 | 早期「设备中心」设计里的操作面，主路径改走统一设备模型 + 网关 WS 之后没人再调。**没测试的最多，真死代码主要在这里** |
| 架构治理：权威声明、边界断言与自检 | 96 | 86 / 10 | 历次重构为「证明收敛了」写的规则库：谁说了算、哪条是主路径、有没有第二个写入方。有测试，但生产里没有一处在真正的决策点调用 |
| 智能体、认知与记忆 | 84 | 38 / 46 | 一半是半成品功能（数字孪生、身份目标、反馈学习），一半是没拆完的 OpenClawd 门面类 |
| 安卓协作的契约、治理与对账层 | 83 | 76 / 7 | 和「架构治理」同一性质，专管安卓：结果分类、恢复打分、协议状态映射。另有几个真动作没接（手表同步、灵动岛路由、显式重连） |
| 配置、启动、安全、扩展与通用基础件 | 80 | 47 / 33 | 安全策略热重载与细粒度判定、MCP 热重载与资源读取、技能包加载、TaskState 写方法、ConfigService 那几维 |
| 能力、模型与执行路由 | 76 | 52 / 24 | 模型下载 API、切换主脑、硬件感知路由三个入口、能力启停、能力总线注册 |
| 持久化、重启恢复与断点续跑 | 52 | 47 / 5 | 「重启后接着干」的能力：**写盘那一半没接**（读的一半接了），设备重连后续发待办也没接 |
| 指标、可观测与审计记录 | 51 | 48 / 3 | 采集点没接：SLO 计数、审计事件、执行事件规范化器。读取面在，所以看到的数不真实 |
| 多设备编组、协同网络与拓扑 | 50 | 39 / 11 | 拓扑运行时「吸收实时事件」的入口、编组加入与角色分配、Mesh 结果合并与 NATS 融合 |
| 节点服务里的方法 | 47 | 2 / 45 | 各独立节点进程里写了、但节点接口没暴露的操作（无人机录像/航点、视频合并、知识库导入导出……） |
| 语音、桌面在场与感知 | 27 | 22 / 5 | 基本是给面板/诊断的查询与测试辅助；没接的动作只有设声音/语速等几个 |

### 2.1 设备与节点（109）

- **设备注册表**：分组与标签（`add_to_group` / `add_tag` 及对应的移除）——设备没有「分组」「标签」这回事在运行；
  `DeviceAgentManager` 的「连接所有设备」「注册新的设备 Agent 类型」。
- **节点发现与注册**：节点加入/更新回调、注销节点、扫描本地 `nodes/` 目录、停止健康监控、网络分区检测。
- **传输**：TCP 直连与局域网找对等端、探测最佳传输；多模态传输的发视频/发截图/分块收发文件；断点续传的收文件。
- **协议转换**：安卓格式、WebSocket 格式的互转（`node_protocol`）。
- **网关杂项**：守护进程崩溃/过载通知三件、唤醒路由的决策回调、会话漫游的关闭/读快照/更新任务状态、旧任务分解器的两种分解。

判断：多数属于被新主路径（统一设备模型 + 网关 WS + 会话迁移规范面）取代的旧操作面。66 个没测试的，多半可以直接删。

### 2.2 架构治理（96）与安卓对账层（83）

这两块性质相同，合计约 180 个，是本仓最有特点的一类：**规则写成了代码，但只有测试在执行规则**。例如
`assert_no_competing_authority`（某个事实只能有一个权威来源）、`assert_canonical_is_decision_authority`
（决策必须走主路径）、`mainline_convergence` 的记录与判定、`release_governance_taxonomy` 的问题分类、
`production_baseline` 的「这个字段归谁」；安卓那边是结果分类、恢复质量打分、会话复用判定、UGCP 协议状态映射（`map_from_*`）。

它们证明的是「规则本身写对了」，**不是**「系统在运行时遵守了规则」——生产代码没有一处在真实的写入或决策点调用它们。
安卓那一块里另有几个真正的动作没接：WearOS 状态同步、给手表推决策、灵动岛式消息路由、`device_reconnect` 消息处理。

判断：要么挑关键的几条接到真实决策点（改热路径，有风险），要么承认它们是审计工具性质、整体降级。安卓那块按你的意思先放着。

### 2.3 智能体、认知与记忆（84）

- **没拆完的门面**：`core/orchestration/` 下的 execution / planning / reflection / helpers 把 OpenClawd 的私有方法包了一层，
  准备拆分大对象用；拆分没做完，门面没人调。
- **半成品功能**：数字孪生（向实体设备推命令、无人机/3D 打印机物理模型、批量耦合）；智能体身份（加/删长期目标、加价值观）；
  团队成员耦合/解耦；工作流的三种入口（单 agent / 团队 / 分形）；反馈学习（记录用户评价、「该不该用本地执行」）；
  用户偏好的「给任务推荐设备」。
- **小件**：认知层的状态判定（`is_narrow` / `is_liminal` 之类）、长期记忆按命名空间遗忘、模式挖掘全量扫描、会话证据导出 JSONL。

判断：门面类跟着「拆不拆 OpenClawd」一起定；半成品功能是产品决定（要就接，不要就删）。

### 2.4 配置、启动、安全、扩展与通用基础件（80）

- **安全**：安全策略按类别/场景判权限、热重载安全策略、检测策略文件变更——**安全策略的热重载和细粒度判定没在运行**；
  工具权限的动态加策略；MCP 调用守护包装（写成可选启用，但从没启用）。
- **扩展**：MCP 的热重载工具、向 worker 广播工具清单、读资源/列资源、通知工具列表变化；技能包加载。
- **任务状态**：统一状态模型 `TaskState` 的 5 个写方法（设目标、设阶段、记评审、标记通过、消除失败点）——那套 JudgeLoop 状态没被用上。
- **其余**：`ConfigService` 那几维（写的键运行时没人读，见 `PANEL_SURFACE_CONVERGENCE.md` 最后一节）、错误峰值检测与错误边界装饰器、
  队列强停、缓存节点状态、启动器的横幅/颜色/依赖顺序小工具。

### 2.5 能力、模型与执行路由（76）

- **模型管理**：`HuggingFaceModelManager` 的下载 LLM / VLM / ASR / Embedding 与后台下载；本地主脑的切换主脑、删除模型、
  「本地主脑优先」路由。
- **路由入口**：硬件感知多模态路由的视觉 / 语音识别 / 带图三个入口。
- **能力**：能力编排器的启用/禁用/重新加载/按关键字查；能力总线注册 MCP 工具、工程能力、资源能力。
- **小件**：选路解释（`explain_selection`）、算力调度器的查询、各种 `is_*` / `has_*` 判定。

### 2.6 持久化与恢复（52）、指标与审计（51）—— 最该先接的两块

- **持久化与恢复**：委托流持久化的 9 个 `persist_*` / `restore_*` 全没人调，恢复协调器却在读它 → 重启后「从检查点恢复」走不到；
  混合编排的「保存执行记录」没人调（加载/恢复有人调）→ 同样只读不写；任务信封的「超时取消」「设备重连后续发待办」没接。
- **指标与审计**：运行 SLO 的 13 个记录函数（`/metrics` 上恒为 0）；审计事件（路由决策、策略决策、故障域）三个发送函数；
  审计账本的哈希链校验；执行事件的四个规范化器。

这两块有个共同点：**读取面都已经对外了，写入/采集那一端没接**，所以看到的是「没出过事」「没有检查点」，而实际是「没人记」。

### 2.7 多设备编组与拓扑（50）

能力/网络运行时「吸收实时事件」的四个入口（设备上下线、心跳、能力变化、传输路径变化）没接 —— 拓扑运行时拿不到实时事件；
编组自动加入、按能力给在线设备分配角色、Mesh 会话协调器的三种结果合并、Mesh-NATS 融合的提交/订阅、蜂群自动扩缩、
代理中继（迁移 Agent、转发任务信封）。和运行时自己登记的 `structural_only` 一致：结构在，事件没接进来。

### 2.8 节点服务里的方法（47）

独立节点进程里写了、但节点的 HTTP 接口没暴露、也没人调的操作：无人机开始/停止录像与执行航点任务、FFmpeg 合并视频、
ADB 集群并行执行、知识库导入导出、自愈节点注册恢复处理器、主动感知节点注销传感器/规则、外部工具包装节点的自定义工具、
认证节点删除用户/查权限、多设备协调节点（Node_71）的故障切换主备设置……45 个没测试。

判断：节点功能「写了一半」—— 要么给节点补接口，要么删。

### 2.9 语音、桌面在场与感知（27）

绝大多数是给面板/诊断用的查询（权限与安全摘要、决策时间线回放、感知源质量）和测试辅助。真正没接的动作只有几个：
设置 TTS 默认声音/语速、语音循环的单次处理、回声判定的便捷函数、声道合成计划。影响很小。

## 3. 值得先看的几簇 —— 「看得见，但不生效」

这几簇的共同点：**对外有读取面，写入/触发端却没接**。读的人看到的是「一切正常」，其实是「没人记」。

1. **运行 SLO 指标只接了一半。** `core/operational_slo_metrics.py` 的 13 个 `record_*`（派发尝试/成功/失败、
   路由拒绝、回退触发、五种恢复结果、启动恢复扫描、审计落盘成败）全部零生产调用方；但 `/metrics`、
   `core/routes/monitoring.py` 的 JSON 指标端点、`core/routes/projection.py` 都在读它的 snapshot。
   结果：这些计数在生产里**恒为 0**。唯一接上的写入是 `openclawd` 里的 `ingest_latency_budget_summary`。
2. **委托流持久化只接了读。** `core/delegated_flow_persistence.py` 的 `persist_all` 与 8 个
   `persist_*`/`restore_*` 零生产调用方；`core/delegated_flow_recovery_coordinator.py` 却在
   `_has_durable_persistence()` 里读 `flow_entity_store` 判断「有没有持久化检查点」。没人写 → 永远读不到
   → 重启后「从检查点恢复」这条分支在生产里不会走到。
3. **会话漫游的一半生命周期没接。** `galaxy_gateway/session_roaming.py` 的 `close_session`、
   `load_snapshot`、`update_task_state` 零调用方；`auto_migrate_on_attention_shift` 只有测试引用。
   （本轮会话迁移规范面接上了迁移那一部分，`set_migration_callback` 也接上了，见第 5 节。）
4. **配置服务的写入口。** `core/config_service.py` 的 `set_provider_api_key`、`set_oneapi`、`set_network_url`、
   `set_toggle`、`set_native_mm_policy`、`set_android_inference_mode` 生产零调用方 —— 面板保存走的是
   `POST /api/config` → `.env` 那一条，两条写路径没合。（复核后发现那几维运行时没有读者，没有「合并」，见第 5 节。）
5. **设备注册表的分组与标签。** `core/device_registry.py` 的 `add_tag`/`remove_tag`/`add_to_group`/
   `remove_from_group` 零调用方、连测试都没有。
6. **事件回调没挂上。** 例如 `UnifiedConfig.on_change`、`ConnectionManager.on_connected`/`on_disconnected`、
   `NodeDiscoveryService.on_node_joined`/`on_node_updated`、`DeviceCommunication.on_device_message`：
   注册回调的入口存在，但没有任何生产代码去注册。

## 4. 两个从真实入口不可达的模块（共 1310 行）

「不可达」＝ 从顶层启动器、网关 app、OpenClawd、API 路由、`nodes/` 等真实入口出发，沿 import 边走不到
（`scripts/check_reachability.py`；**测试不是入口**）。

| 模块 | 行数 | 它是什么（取自它自己的说明） | 谁提到了它 | 为什么说它不生效 |
|---|---|---|---|---|
| `core.posture_contract_canonicalization` | 331 | `source_runtime_posture` 字段的契约校验层：规范化、边界断言、从 payload 取 posture，外加 5 个策略哨兵 | `core/runtime/__init__.py` 惰性再导出表里的**字符串**；3 个模块文档字符串里的「PR-1」 | 全仓没有任何生产代码取用它导出的任何一个名字 —— 校验层存在，但 posture 的产生/写入处没有调用它 |
| `core.truth_conflict_enforcement` | 979 | 设备/任务/会话三个真相面的写权威登记 + 写顺序守卫（`assert_canonical_write_precedes_compat_write` 等）+ 健康快照 | `compat_fallback_authority_guard`、`runtime_invariant_enforcement` 在**描述字符串**里提到它；1 个测试文件 | 没有任何写入点调用这些守卫 —— 它声称的「兼容写之前必先写规范源」在运行时从未被检查过 |

## 5. 随本轮任务顺带处理的

本轮别的任务本来就要动下面这些地方，顺手接上；除此之外清单里的条目**一条都没动**。

- 会话迁移规范面（D3）：漫游会话现在经规范面 `core/session_migration.py` 迁移；`core/event_bridge.py` 原先挂错了
  属性，现在经 `SessionRoamingManager.set_migration_callback` 挂上迁移回调 —— 这一条因此从清单里出去了。
- 面板配置写入合并：复核后没有做「合并」（生效的只有一条写入链路），`ConfigService` 那几个写方法**没动**，
  仍在清单里。见 `docs/PANEL_SURFACE_CONVERGENCE.md` 最后一节。

`config/wiring_baseline.json` 已重记（760 → 755）：基线里有 4 条（`current_runtime_session`、`forget`、
`handle_capability_gap`、`is_verified`）早已有了生产调用方，是过期条目；另 1 条是上面接上的 `set_migration_callback`。

## 6. 可选处置（等所有者定，本轮未执行）

> 所有者 2026-09-28：先把「是干什么的」讲清楚（第 2 节）；删还是接**后面做**，和设备注册下游步骤的「补跑 + 隔离」（G002）放在一块儿。

| 对象 | 选项 | 我的建议 |
|---|---|---|
| 「看得见但不生效」的几簇（第 3 节 1、2） | 接上写入端 / 撤掉读取面 | **接**。读取面已经对外，恒为 0 或恒读不到比没有更误导 |
| `core.local_agent_runtime` | 删 / 保留 | **已接上**（跨设备整体方案阶段 5）：Agent 载体 `device_client --carrier` 在载体端用它跑中心委派的整段目标，正是它「端侧执行沙盒」的本义；服务端仍不用它（INV-008） |
| `core.posture_contract_canonicalization` | 接到 posture 写入处 / 删 | 先看 posture 实际在哪几处产生；只有一两处就接，否则删 |
| `core.truth_conflict_enforcement` | 接到真相写入点 / 删 / 冻结 | 接线要改 UDM / CanonicalTask / 会话真相的**热路径**，风险最高；倾向删或明确标为冻结 |
| 无测试的动作类与事件回调（159 条） | 逐条删 / 接 | 已逐条过（安卓以外），每条的去处见第 7 节 |
| 有测试、无调用方的动作类（188 条） | 逐条删 / 接 | 同上 |
| 查询、谓词、序列化、复位钩子（408 条） | 豁免 / 保持在基线 | 保持在基线即可；复位钩子可整类加进 `check_wiring.py` 的豁免 |

## 7. 每个函数放在哪里（安卓以外的 672 条）

> 所有者 2026-09-28：「700 多个函数，除了安卓部分，都搞清楚可以放在哪里」。
>
> 逐条的结论在 `config/unwired_placement.json`，文末生成段「每个函数放在哪里」按去处列全，每条写着具体放到哪。
> `python scripts/unwired_inventory.py --check` 与 `tests/test_unwired_placement.py` 守着它：清单里每条非安卓函数都要有去处，
> 表里写的每个名字都必须仍在清单里 —— 哪条接上或删掉了，表里那一条要一起删，否则测试失败。
> **这是去处，不是已执行的处置**：本轮没有按它删掉或接上任何一行，删与接仍等所有者安排（和 G002 放在一块儿）。

**怎么判的。** 每一条看四样东西：它自己的说明；它所在的模块被谁导入；同一个对象的其它方法在哪儿被用（「对象已经在那里，
只差这一个方法没调」是最常见的情形）；有没有别的实现已经在做同一件事。结论里提到行号的，都到调用点核对过。
安卓部分（83 条）按所有者安排暂缓，不在其列；另有几条函数本身不在安卓目录、但调用点在安卓处理器里，去处里写明了「安卓相关，先放着」。

| 去处 | 条数 | 说明 |
|---|---:|---|
| 接上 | 215 | 写明调用点。最集中的是 `core/command_router.py`（SLO 计数、审计事件、执行目标策略、扇出后的汇合登记）、启动（`core/startup.py`）、设备注册（`core/udm_registration_hook.py`）、重启恢复（`core/runtime_restart_recovery.py`）；节点服务里的 21 条接在各节点自己的进程里 |
| 挂出来 | 134 | 多数是给**已有**的只读路由补一个字段或端点：`core/routes/projection.py` 18、`diagnostics.py` 16、`operator.py` 14、`models.py` 9；节点自己的 HTTP 应用 15 |
| 删掉 | 170 | 每条写明被什么取代。集中在设备与节点（41，旧的设备中心操作面、零导入的传输模块）、架构治理（41，legacy 分类器与零导入的守卫模块）、配置与基础件（28，含 `ConfigService` 那几维与重复的配置写入口）、智能体（24，`core/orchestration/` 没拆完的门面、零导入的工作流模块） |
| 随对象走 | 91 | 对象上的判定 / 查询 / 扩展点。对象被用到那一处时自然会用，单独「接」没有意义；留在基线即可 |
| 测试钩子 | 50 | 复位、注入、不变量断言。本就不该有生产调用方，可整类加进 `check_wiring.py` 豁免 |
| 框架回调 | 4 | zeroconf 的 `add/update/remove_service` 与 asyncio 的 `error_received`：由框架按名字回调，清单误报 |
| 产品决定 | 8 | 跨设备剪贴板、孪生侧向实体设备下发命令、无人机 / 3D 打印机物理模型、FrugalGPT 级联作为默认对话路由、蜂群自动扩缩、Agent 跨设备迁移。接不接是功能取舍，等所有者定 |

### 7.1 逐条核对时新发现的「看得见，但不生效」

第 3 节那几簇之外，这次逐条看又确认了几处。都是**对外有入口或读取面，但执行端没接**：

1. **零信任安全策略改了不生效。** `PUT /api/v1/security/policy` 改的是 `core/routes/security_policy.py` 里那张规则表；
   这张表唯一的执行方是 `SecurityInterceptor.check_and_intercept`（`core/control_plane/security_interceptor.py`），
   它在生产里没人调。现在改那张表，只有 `/api/v1/security/policy/evaluate` 会按新规则回显，任何真实执行都不经过它。
   （设备命令下发前真正在拦的，是 `core/security_policy_loader.py` 的危险命令清单，那是另一份策略。）
   〔2026-09-29 已接：`CommandRouter._is_high_risk_command` 是「内置高危词表 或 规则表要求确认」，表只能加确认；只因规则表命中的命令审批走 `check_and_intercept`。〕
2. **治理预算只能看，不管事。** 治理策略里的会话 / 每日 / 租户预算（超了 deny 或降级）由
   `BudgetEnforcer.enforce_pre_call` 执行，它零调用；用量也只有外部调 `POST /api/v1/governance/budget/record` 才记。
   模型路由自己的 `cost_budget` 只按单价给提供商重排，不是这套预算。
   〔2026-09-29 已接：`UnifiedLLMRouter` 调模型前问 `get_budget_enforcer()`（deny 策略在调用前拦下），调完按真实用量记账；治理端点读的是同一个执行器。〕
3. **系统资源表永远是空的。** OpenClawd 提供了列出 / 查询 / 设健康度的系统资源工具，
   投影编译器也在读 `get_system_resource_registry()`；但往表里登记资源的五个 `seed_*_resource` 零调用，没有任何地方登记。
   〔2026-09-29 已接：`core/startup.py` 第 9d 步 `seed_builtin_system_resources()` 登记 GitHub / 学术检索 / 工程循环 / 代码沙箱，设备随上下线由 `core/unified/presence_fanout.py` 登记并标可用 / 不可用；工程与资源两类能力同时进能力总线。〕
4. **操作者覆盖（PR-33）只有运行时一半。** `DesktopPresenceRuntime.set_operator_override` 与
   `operator_override_summary` 没有端点，也没有别的调用方 —— 覆盖设不进去，读覆盖的逻辑永远读到空。
5. **安全策略文件不热重载。** OpenClawd 只在初始化时 `load_security_policy()` 一次；
   `check_policy_file_changed` / `reload_security_policy` 零调用，改策略文件要重启才生效。
   〔2026-09-29 已接：`core/periodic_maintenance.py` 每 15 秒查一次，改了就重载（模型路由策略文件同样）。〕
6. **模型下载没有入口。** `HuggingFaceModelManager` 的下载 LLM / VLM / ASR / Embedding 与后台下载都没有端点；
   启动器缺模型时只打印一段 `python -c "..."` 让人手敲。

另有两处是**写了两份、在跑的是另一份**，归为「删掉」而不是「接上」：统一动作生命周期面的四个构造器
（`desktop_presence_runtime` 已就地从执行结果拼出同一张面）；`SecurityPolicy.is_category_allowed` / `is_scene_allowed`
（按设备类型判权，PR-SECURITY-V2 有意去掉了设备类型边界，现在所有设备同权、只看危险命令清单）。

<!-- BEGIN GENERATED: scripts/unwired_inventory.py --write -->

未接线公开能力 **217** 条，分布在 **123** 个文件。

| 维度 | 数 |
|---|---|
| 类方法 / 模块函数 | 155 / 62 |
| 只有测试在引用（写了、测了、没接） | 166 |
| 全仓连测试都没引用 | 51 |
| 所在模块本身从入口不可达 | 0 |

### 按名字表明的角色

| 角色 | 合计 | 其中只有测试引用 | 其中连测试都没有 |
|---|---|---|---|
| 测试复位钩子 | 5 | 5 | 0 |
| 序列化/转换 | 14 | 8 | 6 |
| 事件回调 | 3 | 3 | 0 |
| 判定谓词 | 51 | 44 | 7 |
| 只读查询 | 36 | 31 | 5 |
| 计算/构造 | 23 | 21 | 2 |
| 动作/变更 | 82 | 51 | 31 |
| 其他 | 3 | 3 | 0 |

### 按用途

| 用途 | 条数 | 其中只有测试引用 | 其中连测试都没有 | 文件数 |
|---|---|---|---|---|
| 节点服务里的方法 | 12 | 0 | 12 | 4 |
| 安卓协作的契约、治理与对账层 | 52 | 47 | 5 | 30 |
| 持久化、重启恢复与断点续跑 | 13 | 13 | 0 | 3 |
| 指标、可观测与审计记录 | 7 | 7 | 0 | 6 |
| 架构治理：权威声明、边界断言与自检 | 13 | 12 | 1 | 8 |
| 多设备编组、协同网络与拓扑 | 21 | 15 | 6 | 15 |
| 设备与节点：注册、发现、连接、通信、传输 | 25 | 13 | 12 | 12 |
| 能力、模型与执行路由 | 28 | 22 | 6 | 16 |
| 智能体、认知与记忆 | 23 | 19 | 4 | 14 |
| 语音、桌面在场与感知 | 9 | 9 | 0 | 7 |
| 配置、启动、安全、扩展与通用基础件 | 14 | 9 | 5 | 8 |

### 每个函数放在哪里（安卓部分按所有者安排暂缓，不在其列）

逐条核对的结果在 `config/unwired_placement.json`。这是**去处**，不是已执行的处置：删与接都等所有者定。

| 去处 | 条数 | 意思 |
|---|---|---|
| 接上（`wire`） | 24 | 该有人调它：写明调用点（文件、第几行附近、在做什么的时候） |
| 挂出来（`surface`） | 0 | 该有人读它：写明挂到哪个端点 / 面板 / 诊断输出 |
| 删掉（`delete`） | 11 | 已被别的实现取代或根本没有用途：写明被什么取代 |
| 随对象走（`object`） | 126 | 对象上的判定 / 查询 / 扩展点：对象被用到那一处时自然会用，单独接没有意义 |
| 测试钩子（`testhook`） | 0 | 只为测试或断言存在（复位、注入、不变量断言），不该进生产路径 |
| 框架回调（`framework`） | 0 | 由第三方框架按名字回调（zeroconf、asyncio），清单误报 |
| 产品决定（`product`） | 4 | 接不接是功能取舍，不是技术问题：等所有者定 |
| 合计 | 165 | |

按用途 × 去处：

| 用途 | 接上 | 挂出来 | 删掉 | 随对象走 | 测试钩子 | 框架回调 | 产品决定 | 合计 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 节点服务里的方法 | 0 | 0 | 0 | 12 | 0 | 0 | 0 | 12 |
| 持久化、重启恢复与断点续跑 | 12 | 0 | 0 | 1 | 0 | 0 | 0 | 13 |
| 指标、可观测与审计记录 | 0 | 0 | 0 | 7 | 0 | 0 | 0 | 7 |
| 架构治理：权威声明、边界断言与自检 | 0 | 0 | 2 | 11 | 0 | 0 | 0 | 13 |
| 多设备编组、协同网络与拓扑 | 6 | 0 | 1 | 12 | 0 | 0 | 2 | 21 |
| 设备与节点：注册、发现、连接、通信、传输 | 6 | 0 | 2 | 16 | 0 | 0 | 1 | 25 |
| 能力、模型与执行路由 | 0 | 0 | 5 | 23 | 0 | 0 | 0 | 28 |
| 智能体、认知与记忆 | 0 | 0 | 1 | 22 | 0 | 0 | 0 | 23 |
| 语音、桌面在场与感知 | 0 | 0 | 0 | 8 | 0 | 0 | 1 | 9 |
| 配置、启动、安全、扩展与通用基础件 | 0 | 0 | 0 | 14 | 0 | 0 | 0 | 14 |

<details><summary>接上（wire）— 24 条</summary>

- `core/cross_device_sync.py`
  - `push_task_state_to_device`：安卓相关（推任务状态到手机），先放着；非安卓参与方要这个能力时，放在 core/participant_admission.py 的任务状态更新处
- `core/delegated_flow_recovery_coordinator.py` — `decide_recovery`、`decide_recovery_from_continuity_artifact`、`begin_recovery_attempt`、`complete_recovery_attempt`、`suppress_recovery_attempt`：安卓设备带着在途委托流重连时（galaxy_gateway/android/handlers/registration.py 的重连分支）：先 decide_recovery，再 begin / complete。整个协调器在生产里没有驱动方；安卓相关，按你的意思先放着
- `core/flow_continuity_coordinator.py` — `coordinate_attach`、`coordinate_reconnect`、`coordinate_reattach_process_recreation`、`coordinate_stale_identity`、`coordinate_duplicate_signal`、`coordinate_partial_result`、`coordinate_v2_restart_recovery`：安卓附着 / 重附着 / 重复信号 / 部分结果 / 重启恢复各自的处理点（galaxy_gateway/android/handlers/*）。便捷包装，底下的协调器方法才是本体；安卓相关，先放着
- `core/mesh/live_mesh_session_coordinator.py` — `LiveMeshSessionCoordinator.is_complete`、`LiveMeshSessionCoordinator.add_participant`、`LiveMeshSessionCoordinator.on_android_participant_signal`：安卓 Mesh 参与信号的入口，安卓相关，先放着
- `core/node_protocol.py` — `MessageRouter.send_request`、`ProtocolAdapter.to_android_format`、`ProtocolAdapter.from_android_format`、`ProtocolAdapter.to_websocket_format`、`ProtocolAdapter.from_websocket_format`：安卓 / WebSocket 旧格式互转与节点请求，安卓相关，按所有者的意思先放着；误删后已恢复
- `core/swarm_coordinator.py` — `SwarmCoordinator.build_execution_plan_for_orchestration`、`SwarmCoordinator.device_candidates_from_canonical`：随产品项 6（智能体清单下发的服务端一半）一起接：SwarmCoordinator.dispatch_team 是把智能体清单派到设备的编排入口，网关只把它挂在 app.state 上、没有调用方；device_candidates_from_canonical 补上「没给候选设备时从规范设备表取」
- `galaxy_gateway/ssot.py`
  - `udm_write_upsert`：安卓相关，先放着：唯一合适的调用点是 galaxy_gateway/android_bridge.py 的 _patch_runtime_state_to_udm（现在直连 UDM）；device_router 的同类写法被测试按 _get_udm 桩住

</details>

<details><summary>删掉（delete）— 11 条</summary>

- `core/capability_assimilation.py`
  - `CapabilityAssimilationLayer.assimilate_from_node_info`：唯一的调用方是已删的重复函数（2026-12-26 删 117 个那次）；现在只有测试在用。删除待授权
- `core/capability_enforcement_hardener.py`
  - `audit_capability_override`：唯一的调用方是已删的重复函数（2026-12-26 删 117 个那次）；现在只有测试在用。删除待授权
- `core/e2e_orchestrator.py`
  - `compile_and_run_dag`：唯一的调用方是已删的重复函数（2026-12-26 删 117 个那次）；现在只有测试在用。删除待授权
- `core/mainline_convergence.py`
  - `normalize_cross_subsystem_metadata`：唯一的调用方是已删的重复函数（2026-12-26 删 117 个那次）；现在只有测试在用。删除待授权
- `core/mesh/device_role_allocator.py`
  - `DeviceRoleAllocator.allocate`：唯一的调用方是已删的重复函数（2026-12-26 删 117 个那次）；现在只有测试在用。删除待授权
- `core/model_topology/config_bridge.py` — `ConfigBridge.bridge_provider`、`ConfigBridge.bridge_node_api`、`ConfigBridge.extract_aggregator_hints`：唯一的调用方是已删的重复函数（2026-12-26 删 117 个那次）；现在只有测试在用。删除待授权
- `core/scheduling_truth_harness.py`
  - `SchedulingTruthHarness.assert_convergence`：唯一的调用方是已删的重复函数（2026-12-26 删 117 个那次）；现在只有测试在用。删除待授权
- `galaxy_gateway/agent_bridge.py`
  - `handoff_contract_from_envelope`：唯一的调用方是已删的重复函数（2026-12-26 删 117 个那次）；现在只有测试在用。删除待授权
- `galaxy_gateway/orchestrator/task_orchestrator.py`
  - `TaskOrchestrator.submit_dag_task`：唯一的调用方是已删的重复函数（2026-12-26 删 117 个那次）；现在只有测试在用。删除待授权

</details>

<details><summary>随对象走（object）— 126 条</summary>

- `core/adapters/tcp_adapter.py`
  - `TCPAdapter.connect_to_peer`：send() 已按需临时建连；长连接没有读循环，主动连局域网里所有 _galaxy 广播方也不是该默认做的事
- `core/agent/policy_loader.py`
  - `reload_policies`：策略文件缓存本身带 60 秒 TTL，改了会自己读到；进程里没有任何地方写这几个 .md，显式重载只给手工改文件后想立即生效的人用
- `core/agent_manifest.py`
  - `AgentManifest.create_multi_step_agent`：随 core/routes/nodes.py 创建 Agent 的端点：需要多步顺序 Agent 时从那里调
- `core/canonical_ownership_truth_bridge.py` — `is_recovery_eligible`、`build_ownership_aware_replay_execution_record`：唯一导入方是 core/android_participant_truth_ingress.py：安卓参与方真相那一侧，按所有者安排暂缓
- `core/canonical_task.py`
  - `CanonicalTaskRuntime.list_allocation_records`：分配记录的只读列举；测试靠它核对落盘与重载
- `core/capability_assimilation.py`
  - `CapabilityAssimilationLayer.mark_stale_if_expired`：按心跳年龄判 STALE 需要真实的心跳来源：本机 MCP / 技能提供方、启动器节点从不往同化层发心跳，直接按时扫会在 60 秒后把它们全判 STALE（query_routable_executors 只认 ONLINE，路由随之失效）。设备的离线已经经 UDM 的在线翻转写进同化层（core/unified/presence_fanout.py）。等这些提供方有了心跳再挂进 core/periodic_maintenance.py
- `core/capability_bus.py`
  - `CapabilityBusRole.from_tool_name`：随下面的 register_* 一起：登记时按工具名推断角色
- `core/capability_graph_selection.py`
  - `explain_selection`：选路解释的人话生成器，操作者检查端点目前只给结构化选路结果；要人话时由调用方直接调它（有测试钉住输出）
- `core/capability_network_bridge.py`
  - `explain_joint_selection`：同 explain_selection：联合选路的人话解释，对象方法，按需调用
- `core/capability_network_runtime_policy.py`
  - `query_capable_device_executors`：与已接线的 query_routable_executors（device_pool_manager 在用）重复的窄化版；要么删，要么在需要「只要设备型执行者」的地方替换调用
- `core/capability_runtime/capability_constraint.py`
  - `CapabilityConstraintFlags.has_any_constraint`：值对象上的判断方法，随 capability_runtime 这一对象被消费时一起用
- `core/capability_runtime/capability_preference.py`
  - `CapabilityPreference.has_preference`：值对象上的判断方法，随 capability_runtime 这一对象被消费时一起用
- `core/cognitive/cognitive_activation_budget.py` — `ActivationBudget.is_narrow`、`ActivationBudget.is_moderate`、`ActivationBudget.is_broad`：值对象判定方法，随 kernel/execution_planner 读预算时用
- `core/cognitive/cognitive_execution_policy.py` — `CognitiveExecutionHint.is_manifest`、`CognitiveExecutionHint.is_liminal`、`CognitiveExecutionHint.is_passive`：值对象判定方法（is_liminal / is_manifest / is_passive），调用方目前直接比枚举
- `core/cognitive/liminal_dynamics.py`
  - `LiminalDynamics.can_transition_to_manifest`：can_transition_to_manifest 刻意不接，理由与实测写在 core/cognitive/state_interpreter.py::_apply_hysteresis 的 docstring：驻留闸在转移那一刻分不出「越界后会掉回来」和「越界是对的」，会把分数稳定高的请求一起压成 planning/0.6。阈值调整与转移记账两半已接；驻留闸的取值域留在配置 cognitive_liminal_min_dwell_s，等有能区分两种情形的判据再开
- `core/cognitive/long_term_memory.py`
  - `LongTermMemory.retrieve_entry`：单条取回，随长期记忆被按 id 读取时用
- `core/cognitive/memory_bias_layer.py` — `MemoryBias.is_continuity`、`MemoryBias.is_retrieval`、`MemoryBias.is_novelty`：值对象判定方法，随 execution_planner 消费偏置时用
- `core/cognitive/state_interpreter.py` — `StateInterpreter.interpret_snapshot`、`StateInterpreter.last_region`：解释器的只读方法，随 cognitive_execution_policy 读状态时用
- `core/concurrency_manager.py` — `ConcurrencyManager.run_with_concurrency`、`ConcurrencyManager.run_with_lock`：API 形状的便利方法；调用方都直接用信号量/锁。有新调用需求时才用，否则删
- `core/config_service.py`
  - `ConfigService.is_provider_ready`：随 describe_missing 一起用
- `core/continuum/return_engine.py`
  - `ReturnEngine.force_return`：强制回到静默由 PresenceDirector / 操作者覆盖（PUT /api/v1/operator/override）承担；ReturnEngine 自己的这个入口留作对象方法
- `core/continuum/temporal_engine.py` — `DwellGuard.remaining_ms`、`TemporalEngine.smoothed_signals`：只读快照 / 剩余驻留时长，随 continuum orchestrator 投影时用
- `core/control_plane/swarm_manifest.py`
  - `SwarmAgentManifest.to_agent_execute_payload`：清单对象的转换；core/swarm_coordinator.py 派发蜂群任务时用（它已持有这个对象）
- `core/control_plane/swarm_scaler.py`
  - `SwarmScaler.managed_workers`：随 autoscale 一起
- `core/cross_device_policy/routing_policy.py` — `RoutingPolicy.source_assignment`、`RoutingPolicy.devices_with_role`：策略对象自带查询；读 RoutingPolicy 的地方（model_topology、routing_explanation）按需调用
- `core/degraded_operation_envelope.py`
  - `envelope_summary`：降级信封的紧凑摘要，openclawd 构造信封后按需调用；投影端点已直接给出完整信封
- `core/device_agent_manager.py`
  - `DeviceAgentManager.register_agent_type`：扩展点：新的设备 Agent 类型需要时由插件/启动配置调用；目前没有第二种类型，留着不接
  - `DeviceAgentManager.connect_all`：launcher/core_services.py 刚建出来的实例里没有任何 Agent，在那里调是空操作；设备 Agent 在 register_device 时各自连接，这是「全部重连」的备用 API
- `core/device_formation/formation_runtime_coordinator.py`
  - `FormationParticipantStatus.is_viable`：参与者状态自带判定；编组调度选参与者时用
- `core/device_orchestrator.py`
  - `DeviceOrchestrator.parallel_commands`：已被 POST /api/v1/devices/parallel 取代：那条路走 CommandRouter.route_envelope() 规范入口；这个方法直发各设备、绕过规范准入，不再挂出来
- `core/device_registry.py`
  - `DeviceRegistry.project_to_contract`：把旧记录投影成规范 RegisteredRuntime：留到旧注册表整体退役时一起删，退役前是迁移工具
- `core/device_worker_convergence.py`
  - `DeviceWorkerConvergence.is_worker_registered`：core/unified/device_manager.py（已用这个类）派发前判断设备是否已作为 NATS Worker 在线时用
- `core/duplex_presence_bridge.py`
  - `DuplexPresenceBridge.presence_handle`：只读属性，随 voice_loop / conversation_mainline 需要在场句柄时读
- `core/execution/decision_executor.py`
  - `PolicyGate.check_action_level`：随 PolicyGate 一起：openclawd 已用 PolicyGate 的其它判定
- `core/execution_observability/event_schema.py`
  - `ExecutionEvent.projection_summary`：ExecutionEvent 自带的摘要；/api/v1/observability/execution/* 返回事件时按需调用
- `core/execution_observability/executor_level.py`
  - `ExecutorLevel.from_win_exec_level`：枚举换算；构造执行事件时用
- `core/execution_observability/trace_schema.py` — `TraceCorrelation.from_e2e_context`、`TraceCorrelation.from_task_graph`：TraceCorrelation 的构造器；从任务图出事件时用（随 normalize_task_graph_result 一起接）
- `core/huggingface_model_manager.py` — `HuggingFaceModelManager.download_llm`、`HuggingFaceModelManager.download_vlm`、`HuggingFaceModelManager.download_asr`、`HuggingFaceModelManager.download_embedding`：按类别的便捷下载，带默认模型（ASR 默认 faster-whisper-medium、向量默认 bge-large-zh-v1.5）；所有者复核后保留。HTTP 下载接口 POST /api/v1/models/download 走同一个 download()，经 download_background 带进度与去重
- `core/mesh/body_mesh_registry.py`
  - `BodyEntry.has_role`：条目自带判定；core/routes/panel.py 等读 BodyEntry 的地方按角色筛选时用
- `core/model_topology/canonical_model_supply_state.py`
  - `NativeMultimodalCapabilityRegistry.register_many`：登记能力记录的批量版，随 NativeMultimodalCapabilityRegistry 被批量填充时用
- `core/model_topology/model_supply_graph.py` — `ModelSupplyGraph.edges_of_kind`、`ModelSupplyGraph.nodes_by_category`、`ModelSupplyGraph.nodes_by_provider`：图的查询方法：随 core/model_topology/routing_policy.py 需要按类别/供应商筛选时用
- `core/model_topology/provider_inventory.py` — `ProviderInventory.unavailable_entries`、`ProviderInventory.top_by_quality`、`ProviderInventory.top_by_speed`、`ProviderInventory.top_by_composite`：清单只能由 runtime/config.json 的 provider 维度（没有运行时读取方、是座孤岛，tests/test_config_json_dims_have_no_runtime_reader.py 钉着）或已退役的 dashboard 快照构造，接进只读视图会让面板拿没人遵守的数据当事实。要用它，先要有从运行中的路由器构造清单的来源；诊断面现在直接读路由器（/api/v1/diagnostics/internals/provider_inventory）
- `core/multi_subject_closure_machine.py` — `ClosureTerminalKind.is_success_family`、`ClosureTerminalKind.is_partial_family`、`ClosureTerminalKind.is_failure_family`：枚举分族判定，随 galaxy_gateway/multi_subject_closure_surface.py 需要时用
- `core/multimodal/perception_source_registry.py`
  - `PerceptionSourceRegistry.mark_inactive`：感知源健康上报：由采集端在关闭时调，随 run_source_recovery_cycle 一起接
  - `PerceptionSourceRegistry.mark_degraded`：感知源健康上报：由采集端在读帧失败时调，随 run_source_recovery_cycle 一起接
  - `PerceptionSourceRegistry.sources_by_type`：按类型查询，随调用方需要时用
- `core/network_topology_runtime.py`
  - `NetworkTopologyRuntime.remove_edge`：拓扑图的删边操作；断开现在按节点整体移除，单条边撤下时用
- `core/node_cognition_activation.py` — `evaluate_activation_eligibility`、`transition_activation_state`：节点激活资格判定 + 状态迁移：随「节点按角色激活」这一对象一起接；core/routes/projection.py 已读本模块其余部分
- `core/node_registry.py`
  - `NodeRegistry.register_node_class`：随 NodeRegistry 这一对象：若保留则由 launcher/node_startup.py 调用；与 NodeFabricRegistry 职责重叠，二选一时一起定
  - `NodeRegistry.start_health_monitor`：随 NodeRegistry 这一对象：若保留则由 launcher/node_startup.py 调用；与 NodeFabricRegistry 职责重叠，二选一时一起定；健康监控目前由 NodeFabricRegistry 心跳超时承担
  - `NodeRegistry.stop_health_monitor`：随 NodeRegistry 这一对象：若保留则由 launcher/node_startup.py 调用；与 NodeFabricRegistry 职责重叠，二选一时一起定
  - `NodeRegistry.load_all_nodes`：随 NodeRegistry 这一对象：若保留则由 launcher/node_startup.py 调用；与 NodeFabricRegistry 职责重叠，二选一时一起定
- `core/nodes/node_fabric_registry.py`
  - `NodeFabricRegistry.mark_offline_if_stale`：启动器拉起的节点存活由进程 / HTTP 健康判（launcher/node_startup.py 进程退出时写 offline），从不往 NodeFabricRegistry 发心跳 —— 按心跳年龄扫，60 秒后全部节点会被判离线。只对真在发心跳的节点（远端自注册）才成立，等那类节点出现再按来源分开扫
  - `NodeFabricRegistry.list_by_capability`：NodeFabricRegistry 的只读查询面；按能力选路走的是 CapabilityRegistry 与能力网络联合选择（command_router 已在用），节点表按能力查是与 list_all / get 对称的读接口，保留
  - `NodeFabricRegistry.list_by_architectural_class`：注册表上的按类筛选；唯一调用方（节点边界报告）已随 2026-12 治理冗余清理删除
  - `NodeFabricRegistry.expire_stale_capabilities`：节点能力条目的时间戳只在注册时写一次，没有刷新来源；按时扫会在 5 分钟后把启动器节点的能力全部清出 CapabilityRegistry。等节点有了能力刷新 / 心跳再挂进 core/periodic_maintenance.py
- `core/operator_execution_observability_surface.py`
  - `OperatorExecutionEvidenceEntry.requires_operator_attention`：证据条目自带判定；operator 面汇总「需要人看」时用
- `core/orchestration/lifecycle.py` — `LifecycleManager.is_cancelled`、`LifecycleManager.finalise_plan`：LifecycleManager 已被 openclawd 使用；这两个方法是薄委托，调用方直接用内部实现
- `core/orchestration/state.py`
  - `SessionMemoryManager.record_turn`：openclawd 已持有 SessionMemoryManager；对话轮次写入目前走 session_manager，二者重叠，定一个
- `core/perception/desktop_perception_store.py`
  - `DesktopPerceptionStore.take_fresh_system_audio_for_autoinject`：系统播放声已经经 build_multimodal_context 作为原生模态注入请求；转写式注入目前只给麦克风开（GALAXY_DESKTOP_AUDIO_AUTOINJECT，默认关）。系统播放声比麦克风更敏感（会议、私信语音），要不要另开一道转写注入由所有者决定，不替你打开
- `core/presence/presence_director.py` — `PresenceDirector.on_phase_transition`、`PresenceDirector.refresh_presence`：跨设备在场投射只产出 PRESENCE_PROJECTED 事件，全仓没有把这类事件送到设备的传输 —— 唯一的通配订阅方是本机面板桥（只会触发本机面板重推）。接上只会在每次相位切换时产生没人收的事件。等设备侧有在场渲染通道再接（按「只有电脑发起的进三态」，也只在电脑发起的跨设备任务里触发）
- `core/reliability_contract/retry_policy.py`
  - `RetryPolicy.has_retries`：值对象判定，随重试策略被消费时用
- `core/remote_execution_mode_resolver.py`
  - `ModeResolutionResult.as_remote_execution_mode`：结果对象上的转换方法，调用方需要枚举时用
- `core/runtime_readiness_matrix.py`
  - `is_release_blocked`：core/routes/operator.py 已读就绪矩阵；需要布尔时用
- `core/slo_metrics.py`
  - `SLOMetrics.startup_duration_ms`：启动耗时已在 snapshot() 的 startup.duration_ms 里经 GET /api/v1/slo/metrics 给出；属性本身只是对象访问器
- `core/streaming_speech.py`
  - `IncrementalSpeaker.spoke_anything`：只读属性，core/routes/chat.py 判断是否已边生成边念时用
- `core/subject_facing_foreground.py`
  - `SubjectFacingForeground.is_completed`：对象判定，core/routes/chat.py 已持有该对象
- `core/system_orchestrator.py`
  - `SystemOrchestrator.register_hook`：启动编排的扩展点：插件要挂启动阶段钩子时用
- `core/target_device_validator.py`
  - `CanonicalValidationInput.from_legacy`：随 validate_target_device_from_canonical 一起：旧调用方数据 → 规范输入
- `core/task_cost_ledger.py`
  - `current_task_bill`：上下文变量访问器：HTTP 请求自己的上下文里永远没有在途账单，挂成端点恒为 null；结清的账单已由 GET /api/v1/cost/tasks 给出
- `core/task_graph_runtime.py`
  - `TaskGraphRuntime.register_fanout`：任务图的并行分支登记；现在并行派发走子任务链，图上只在要画扇出边时用
- `core/unified/capability_resolver.py`
  - `CapabilityResolver.resolve_by_tag`：按标签查契约；随 CapabilityResolver 被按标签查询时用
- `core/unified/command_envelope.py` — `CommandEnvelope.make_cancel`、`CommandEnvelope.make_interrupt`、`CommandEnvelope.is_cancel`：make_cancel / make_interrupt / is_cancel：取消目前只在本进程生效（core/routes/tasks.py → OpenClawd cancel_registry），没有把取消下发到设备的通道；CommandEnvelope 在全仓只用来记审计日志（e2e_orchestrator / task_orchestrator 的 log_command_envelope），造出来的 CANCEL / INTERRUPT 信封没有发送方。设备侧有取消处理时再接
- `core/unified/idempotency.py`
  - `IdempotencyStore.record_failed`：整个 IdempotencyStore 在生产里没有使用者（get_idempotency_store 只被 core/unified/__init__.py 再导出）；投递路径真接入幂等存储时，失败分支一并调它
- `core/unified/release_gate.py`
  - `ReleaseGate.require_enabled`：开关对象上的强制判定；生产里用的是 is_enabled
- `core/unified/state_schema.py` — `TaskState.add_judge_record`、`TaskState.mark_verified`、`TaskState.resolve_failure`、`TaskState.set_goal`、`TaskState.set_phase`：TaskState 的 JudgeLoop 字段写入：core/task_lifecycle.py 已持有 TaskState，JudgeLoop 真跑起来时一起用
- `core/unified_action_lifecycle_surface.py`
  - `UnifiedActionLifecycleSurface.is_android_result_first_class`：对象上的判定方法，desktop_presence_runtime 拼出的那张面被读时用
  - `UnifiedActionLifecycleSurface.has_blocker`：对象上的判定方法，desktop_presence_runtime 拼出的那张面被读时用
  - `build_from_normalizer_outcome`：输入是 AndroidResultNormalizerOutcome：安卓结果那一侧，按所有者安排暂缓
- `core/vector_backend.py`
  - `_QdrantBackend.add_document_vector`：Qdrant 专用带向量索引，随 Node_105 知识库需要外部向量时用
- `core/voice_duplex_session.py`
  - `DuplexSession.next_event`：同步取事件的便利方法，异步迭代是规范用法
- `core/voice_loop.py`
  - `VoiceLoop.process_once`：所有者决定保留：VoiceLoop 的非流式一次性处理入口（预录音频）。实时路径 VoiceLoop.start() → AudioCaptureService.add_whisper_callback 已改走 modality_bridge.transcribe_pcm（原生听优先、回落 Whisper）；一次性转写的 HTTP 面是 /v1/audio/transcriptions
- `launcher/nodes.py`
  - `equivalent_legacy_command`：存在只为让「每种老用法都有新写法」可测（docstring 写明，tests/test_launcher_nodes.py 在用）；旧 system_manager.py 已退役，运行期不该再提示老写法
- `nodes/Node_116_ExternalToolWrapper/main.py`
  - `ExternalToolWrapper.register_custom_handler`：扩展点：随 execute_custom 一起
- `nodes/Node_43_MAVLink/universal_drone_controller.py` — `UniversalDroneController.start_recording`、`UniversalDroneController.stop_recording`、`UniversalDroneController.execute_waypoint_mission`：无人机航点任务与录像：设备能力，等有真实无人机接入时由节点 app 挂出；误删后已恢复
- `nodes/Node_71_MultiDeviceCoordination/core/canonical_device_view_adapter.py`
  - `CoordinationDeviceView.mark_task_assigned`：节点内部的本地占用标记；派活走 core/device_orchestrator，这里只在节点自己排队时用
  - `CoordinationDeviceView.mark_task_released`：与 mark_task_assigned 成对
- `nodes/Node_71_MultiDeviceCoordination/main.py` — `Device.to_unified_model`、`Device.from_unified_model`、`MultiDeviceCoordinator.ingest_canonical_device_view`、`MultiDeviceCoordinator.ingest_canonical_device_view_dict`、`MultiDeviceCoordinator.remove_canonical_device_view`、`MultiDeviceCoordinator.list_canonical_views`：统一 DeviceModel 与节点 Device 的互转，随 Node_71 对接网关设备模型时用

</details>

<details><summary>产品决定（product）— 4 条</summary>

- `core/control_plane/swarm_scaler.py`
  - `SwarmScaler.autoscale`：core/master_brain.py 已持有 SwarmScaler 但没驱动；要蜂群自动扩缩就放在 master_brain 的周期循环里 —— 这是产品决定
- `core/desktop_presence_runtime.py`
  - `DesktopPresenceRuntime.run_source_recovery_cycle`：主音视频源失效后重新选主；要不要自动跑由所有者定
- `core/device_orchestrator.py`
  - `DeviceOrchestrator.sync_clipboard`：跨设备剪贴板是产品功能：要不要做由所有者决定；做就挂 core/routes/devices.py
- `core/proxy_relay.py`
  - `ProxyRelay.relay_agent_manifest`：把 Agent 从一台设备迁到另一台 —— 依赖端侧执行沙盒（不可达模块 local_agent_runtime），要做就和它一起定

</details>

### 按子系统

| 子系统 | 条数 | 文件数 |
|---|---|---|
| `core/（其余单文件）` | 40 | 28 |
| `core/android_*` | 20 | 13 |
| `core/cognitive/` | 13 | 6 |
| `galaxy_gateway/` | 12 | 6 |
| `core/model_topology/` | 11 | 4 |
| `core/node_*` | 11 | 3 |
| `core/unified/` | 11 | 5 |
| `core/attached_runtime_*` | 10 | 5 |
| `nodes/Node_71_MultiDeviceCoordination/` | 8 | 2 |
| `core/capability_*` | 7 | 6 |
| `core/flow_*` | 7 | 1 |
| `core/mesh/` | 7 | 4 |
| `core/delegated_*` | 6 | 2 |
| `core/device_*` | 6 | 4 |
| `core/execution_observability/` | 4 | 3 |
| `core/nodes/` | 4 | 1 |
| `core/canonical_*` | 3 | 2 |
| `core/continuum/` | 3 | 2 |
| `core/control_plane/` | 3 | 2 |
| `core/multimodal/` | 3 | 1 |
| `core/orchestration/` | 3 | 2 |
| `nodes/Node_43_MAVLink/` | 3 | 1 |
| `core/capability_runtime/` | 2 | 2 |
| `core/cross_device_policy/` | 2 | 1 |
| `core/presence/` | 2 | 1 |
| `core/task_*` | 2 | 2 |
| `core/adapters/` | 1 | 1 |
| `core/agent/` | 1 | 1 |
| `core/cross_*` | 1 | 1 |
| `core/desktop_*` | 1 | 1 |
| `core/device_formation/` | 1 | 1 |
| `core/execution/` | 1 | 1 |
| `core/operator_*` | 1 | 1 |
| `core/perception/` | 1 | 1 |
| `core/reliability_contract/` | 1 | 1 |
| `core/runtime_*` | 1 | 1 |
| `core/ugcp_*` | 1 | 1 |
| `core/v2_*` | 1 | 1 |
| `launcher/` | 1 | 1 |
| `nodes/Node_116_ExternalToolWrapper/` | 1 | 1 |

### 从真实入口不可达的模块

| 模块 | 行数 |
|---|---|
| `core.delegated_runtime_dispatch_intent` | 1114 |
| `core.fusion_entry_adapter` | 252 |

### 逐文件清单

按用途分组，每个函数后面是它**自己的说明**（docstring 第一行，原文照录；没写说明的标「无说明」）。
标记：`T` 只有测试在引用；`—` 连测试都没有。

<details><summary>节点服务里的方法 — 12 条</summary>

- `nodes/Node_116_ExternalToolWrapper/main.py`
  - `ExternalToolWrapper.register_custom_handler` — — 注册自定义处理器
- `nodes/Node_43_MAVLink/universal_drone_controller.py`
  - `UniversalDroneController.start_recording` — — 开始录像
  - `UniversalDroneController.stop_recording` — — 停止录像
  - `UniversalDroneController.execute_waypoint_mission` — — 执行航点任务
- `nodes/Node_71_MultiDeviceCoordination/core/canonical_device_view_adapter.py`
  - `CoordinationDeviceView.mark_task_assigned` — — Record a coordination-local task assignment.
  - `CoordinationDeviceView.mark_task_released` — — Record that a task has been released from this device.
- `nodes/Node_71_MultiDeviceCoordination/main.py`
  - `Device.to_unified_model` — — 转换为统一 DeviceModel。
  - `Device.from_unified_model` — — 从统一 DeviceModel 创建 Node_71 Device。
  - `MultiDeviceCoordinator.ingest_canonical_device_view` — — 将规范设备投影（RegisteredRuntimeDevice）摄取为本地协调视图。
  - `MultiDeviceCoordinator.ingest_canonical_device_view_dict` — — 将字典格式的规范投影摄取为本地协调视图（canonical intake — PR-7）。
  - `MultiDeviceCoordinator.remove_canonical_device_view` — — 从本地协调运行时中移除设备的规范视图（协调本地操作）。
  - `MultiDeviceCoordinator.list_canonical_views` — — 列出所有本地协调视图。

</details>

<details><summary>安卓协作的契约、治理与对账层 — 52 条</summary>

- `core/android_acceptance_evidence_store.py`
  - `clear_device_acceptance_evidence` T — 清理 acceptance 证据（测试辅助）。
- `core/android_delegated_runtime_audit.py`
  - `record_delegated_execution_signal` T — Record receipt of an Android ``delegated_execution_signal`` wire event.
  - `android_audit_snapshot` T — Return a point-in-time snapshot of the Android delegated audit ring.
- `core/android_delegated_runtime_lifecycle_coordinator.py`
  - `AndroidDelegatedRuntimeLifecycleCoordinator.on_participant_truth_update` T — Handle an explicit Android participant truth update message.
- `core/android_device_state_store.py`
  - `reset_android_device_state_store` T — Reset the singleton (for test isolation only).
- `core/android_evaluator_artifact_ingress.py`
  - `AndroidEvaluatorArtifactRegistry.list_for_kind` — — Return up to *n* most-recent artifacts of the given *kind*.
- `core/android_mode_gate_policy.py`
  - `apply_mode_switch_to_registry` T — Apply mode-switch semantics to the AttachedRuntimeSessionRegistry entry.
- `core/android_network_participation.py`
  - `apply_participation_signal` T — Return a new :class:`AndroidNetworkParticipationState` after applying *signal*.
- `core/android_nl_semantic_chain_contract.py`
  - `is_android_nl_carrier` T — Return True when *source* is one of the recognized Android NL transport sources.
  - `build_android_nl_carrier_context` T — Build a canonical Android NL ingress_carrier_context dict.
  - `assert_v2_is_semantic_authority` T — Assert that *result* confirms V2 as the LLM semantic authority.
  - `assert_android_nl_carrier` T — Assert that *result* confirms an Android device is the NL carrier.
  - `assert_nl_path_type` T — Assert that *result* has the expected ``nl_path_type`` in its carrier context.
- `core/android_originated_authority_boundary.py`
  - `is_android_main_chain_eligible` T — Return True iff this participation type MUST enter the V2 main chain.
  - `assert_android_cannot_override_center` T — Assert that a classification never grants center authority override.
- `core/android_participant_session_state.py`
  - `participant_session_snapshot` T — Return a :class:`AndroidParticipantSessionSnapshot` of the ring buffer.
- `core/android_participant_truth_ingress.py`
  - `AndroidParticipantTruthKind.affects_canonical_state` T — Return True iff this kind materially updates V2 canonical state.
  - `AndroidParticipantTruthKind.is_non_closure_signal` — — Return True iff this kind must never assert canonical task closure.
- `core/android_v2_canonical_default_runtime_path.py`
  - `classify_android_v2_path` T — Classify the current Android-V2 runtime path.
- `core/android_v2_continuity_contract.py`
  - `is_android_v2_continuity_healthy` T — Return True iff the joint continuity contract snapshot has no failures.
- `core/attached_runtime_recovery_readiness.py`
  - `clear_seq_context_for_reconnect` T — Clear the sequence-index entry for *context_key* after a reconnect.
- `core/attached_runtime_reuse_binding.py`
  - `ReuseInvalidationReason.is_lifecycle_invalidation` T — Return True if the reason stems from an attachment lifecycle signal.
  - `AttachedRuntimeReuseBindingRecord.is_invalidated` T — Return True if the binding has been invalidated.
  - `AttachedRuntimeReuseBindingRecord.has_dispatch_binding` T — Return True if a dispatch binding id has been registered.
- `core/attached_runtime_reuse_dispatch.py`
  - `ReuseDispatchResolution.is_reusable` T — Return ``True`` when the resolution kind is ``reused``.
  - `ReuseDispatchResolution.has_no_binding` T — Return ``True`` when the resolution kind is ``no_binding``.
  - `ReuseDispatchResolution.is_new_binding` T — Return ``True`` when the resolution kind is ``new_binding``.
- `core/attached_runtime_session.py`
  - `AttachedRuntimeSessionRecord.is_eligible_for_execution` T — Return True if this session is eligible for execution scheduling.
- `core/attached_runtime_session_registry.py`
  - `lookup_session_by_attachment_id` T — Look up a registry entry by *runtime_attachment_session_id*.
  - `record_mode_switch_in_session` T — Record a mode transition in the active session entry for *device_id*.
- `core/conversation_continuity_truth.py`
  - `ConversationContinuityClass.is_terminal_loss` T — True when continuity is definitively lost and cannot be inferred.
- `core/delegated_flow_entity.py`
  - `DelegatedFlowPhase.is_executing_or_later` T — Return True if Android execution has begun (executing, reconciling, or terminal).
- `core/inflight_task_continuity_contract.py`
  - `TaskContinuityStatus.requires_action` T — True when explicit external action is required to proceed.
- `core/mesh/android_mesh_participant_signal_adapter.py`
  - `classify_android_proof_quality_for_signals` T — Convenience wrapper: classify proof quality from a raw signal list.
  - `apply_android_participation_signals_batch` T — Apply a list of Android participation signals to a coordinator.
- `core/offline_replay_ordering_contract.py`
  - `evaluate_replay_sequence` T — Evaluate a replay sequence against the V2 offline replay ordering contract.
- `core/pr4_operator_action_governance.py`
  - `clear_operator_action_audit_log` T — Clear the in-process audit log.  For testing only.
- `core/takeover_tracking.py`
  - `TakeoverTrackingRecord.was_accepted` T — Return True when the takeover was accepted.
  - `TakeoverTrackingRecord.was_rejected` T — Return True when the takeover was rejected.
  - `list_takeover_records_for_session` T — Return all :class:`TakeoverTrackingRecord` instances for *session_id*,
  - `takeover_tracking_snapshot` T — Return a :class:`TakeoverTrackingSnapshot` of the ring buffer.
- `core/ugcp_truth_event_model.py`
  - `is_authoritative_transition_event` T — 无说明
- `core/v2_android_truth_ssot.py`
  - `build_v2_android_truth_block_multi` T — 为多个设备批量构建 Android truth block。
- `galaxy_gateway/android/handlers/generic.py`
  - `is_generic_forward_blocked_message_type` T — Return whether a message type must bypass generic forward.
  - `is_generic_forward_compat_message_type` T — Return whether a message type is allowed through generic-forward compat gate.
- `galaxy_gateway/android/handlers/registration.py`
  - `clear_registration_gaps` T — Remove registration gap records.
  - `handle_device_reconnect` — — Handle an explicit ``device_reconnect`` wire message.
- `galaxy_gateway/android_bridge.py`
  - `AndroidBridge.route_liquid_message` — — 灵动岛式消息路由。
  - `AndroidBridge.cache_transport_handle` T — 将设备的 transport/session handle 写入 bridge 拥有的 operational cache。
  - `AndroidBridge.push_decision_to_wearos` — — 向 WearOS 设备推送决策通知。
  - `AndroidBridge.query_elements` T — Android GUI action adapter — translate element query to AIP protocol and send.
  - `AndroidBridge.send_takeover_request` T — Send a ``takeover_request`` downlink to an Android device.

</details>

<details><summary>持久化、重启恢复与断点续跑 — 13 条</summary>

- `core/delegated_flow_recovery_coordinator.py`
  - `decide_recovery` T — Convenience wrapper: decide recovery action for *flow_id*.
  - `decide_recovery_from_continuity_artifact` T — Convenience wrapper: decide recovery using a ContinuityDecisionArtifact.
  - `begin_recovery_attempt` T — Convenience wrapper: begin a new recovery attempt for *flow_id*.
  - `complete_recovery_attempt` T — Convenience wrapper: mark a recovery attempt as completed/failed.
  - `suppress_recovery_attempt` T — Convenience wrapper: explicitly suppress a recovery attempt.
- `core/flow_continuity_coordinator.py`
  - `coordinate_attach` T — Convenience wrapper: decide continuity for a fresh Android attach.
  - `coordinate_reconnect` T — Convenience wrapper: decide continuity for a transport reconnect.
  - `coordinate_reattach_process_recreation` T — Convenience wrapper: decide continuity for process-recreation re-attach.
  - `coordinate_stale_identity` T — Convenience wrapper: decide continuity for a stale-identity signal.
  - `coordinate_duplicate_signal` T — Convenience wrapper: decide continuity for a potential duplicate signal.
  - `coordinate_partial_result` T — Convenience wrapper: decide continuity for a partial-result delivery.
  - `coordinate_v2_restart_recovery` T — Convenience wrapper: decide continuity after a V2 restart.
- `core/task_graph_runtime.py`
  - `TaskGraphRuntime.register_fanout` T — Register a multi-target fanout from one parent to multiple children.

</details>

<details><summary>指标、可观测与审计记录 — 7 条</summary>

- `core/execution_observability/event_schema.py`
  - `ExecutionEvent.projection_summary` T — Return a compact summary suitable for Status Board / Manifest consumers.
- `core/execution_observability/executor_level.py`
  - `ExecutorLevel.from_win_exec_level` T — Convert a ``WinExecLevel`` enum value (or its string repr).
- `core/execution_observability/trace_schema.py`
  - `TraceCorrelation.from_e2e_context` T — Normalise trace fields from ``core/e2e_orchestrator.py`` context dicts.
  - `TraceCorrelation.from_task_graph` T — Normalise from a :class:`~core.task_graph.TaskGraph` instance.
- `core/operator_execution_observability_surface.py`
  - `OperatorExecutionEvidenceEntry.requires_operator_attention` T — True iff operator intervention or review is indicated.
- `core/slo_metrics.py`
  - `SLOMetrics.startup_duration_ms` T — Startup duration in milliseconds, or ``None`` if not yet recorded.
- `core/task_cost_ledger.py`
  - `current_task_bill` T — 无说明

</details>

<details><summary>架构治理：权威声明、边界断言与自检 — 13 条</summary>

- `core/canonical_ownership_truth_bridge.py`
  - `is_recovery_eligible` T — Return ``True`` when *ownership_boundary* allows canonical recovery admission.
  - `build_ownership_aware_replay_execution_record` T — Return a copy of *base_record* with ``participant_ownership_boundary`` populated.
- `core/mainline_convergence.py`
  - `normalize_cross_subsystem_metadata` T — Coerce a raw metadata dict from any subsystem into a canonical frame.
- `core/multi_subject_closure_machine.py`
  - `ClosureTerminalKind.is_success_family` T — 无说明
  - `ClosureTerminalKind.is_partial_family` T — 无说明
  - `ClosureTerminalKind.is_failure_family` T — 无说明
- `core/runtime_readiness_matrix.py`
  - `is_release_blocked` T — Return ``True`` when the readiness matrix verdict is BLOCKED.
- `core/scheduling_truth_harness.py`
  - `SchedulingTruthHarness.assert_convergence` T — Assert that the three scheduling truth sources are convergent.
- `core/subject_facing_foreground.py`
  - `SubjectFacingForeground.is_completed` — — Return True iff subject has completed an action.
- `core/system_orchestrator.py`
  - `SystemOrchestrator.register_hook` T — Register an additional hook to run during *phase*.
- `core/unified_action_lifecycle_surface.py`
  - `UnifiedActionLifecycleSurface.is_android_result_first_class` T — Return True iff an Android-side result has been set as first-class.
  - `UnifiedActionLifecycleSurface.has_blocker` T — Return True iff a canonical blocker is present.
  - `build_from_normalizer_outcome` T — Build a surface entry from an AndroidResultNormalizerOutcome.

</details>

<details><summary>多设备编组、协同网络与拓扑 — 21 条</summary>

- `core/capability_network_bridge.py`
  - `explain_joint_selection` T — Produce a full human-readable explanation for a :class:`JointSelectionResult`.
- `core/capability_network_runtime_policy.py`
  - `query_capable_device_executors` T — Query the canonical runtime for *device*-kind executors that are online
- `core/control_plane/swarm_manifest.py`
  - `SwarmAgentManifest.to_agent_execute_payload` T — Convert to an ``agent_execute`` command payload dict.
- `core/control_plane/swarm_scaler.py`
  - `SwarmScaler.autoscale` T — Evaluate + act in a single call.
  - `SwarmScaler.managed_workers` — — Return the list of worker agent IDs managed by the scaler for *team_id*.
- `core/cross_device_policy/routing_policy.py`
  - `RoutingPolicy.source_assignment` T — Return the SOURCE assignment entry, if any.
  - `RoutingPolicy.devices_with_role` T — Return all assignments that match *role*.
- `core/cross_device_sync.py`
  - `push_task_state_to_device` — — Push task state update to a specific Android device.
- `core/device_formation/formation_runtime_coordinator.py`
  - `FormationParticipantStatus.is_viable` T — Return True if this participant can contribute to execution.
- `core/device_worker_convergence.py`
  - `DeviceWorkerConvergence.is_worker_registered` — — Check if a device has been registered as a NATS Worker.
- `core/mesh/body_mesh_registry.py`
  - `BodyEntry.has_role` — — Return ``True`` if this entry carries the given role.
- `core/mesh/device_role_allocator.py`
  - `DeviceRoleAllocator.allocate` T — Allocate roles for a single device and update the registry.
- `core/mesh/live_mesh_session_coordinator.py`
  - `LiveMeshSessionCoordinator.is_complete` T — True when all registered participants have contributed or dropped.
  - `LiveMeshSessionCoordinator.add_participant` T — Register a new participant or update an existing one.
  - `LiveMeshSessionCoordinator.on_android_participant_signal` T — Route an Android-originated mesh participation signal to this coordinator.
- `core/network_topology_runtime.py`
  - `NetworkTopologyRuntime.remove_edge` T — Remove an edge; ``False`` if not present.
- `core/presence/presence_director.py`
  - `PresenceDirector.on_phase_transition` T — React to a cognitive phase transition.
  - `PresenceDirector.refresh_presence` T — Unconditionally project *cognitive_state* to all mesh devices.
- `core/proxy_relay.py`
  - `ProxyRelay.relay_agent_manifest` — — Agent Manifest 中继 — 从一台设备迁移 Agent 到另一台
- `core/swarm_coordinator.py`
  - `SwarmCoordinator.build_execution_plan_for_orchestration` — — PR-11: Build a canonical :class:`~core.schemas.execution_plan.ExecutionPlan`
  - `SwarmCoordinator.device_candidates_from_canonical` T — Build a ``DeviceScoreInput`` list from canonical device projections.

</details>

<details><summary>设备与节点：注册、发现、连接、通信、传输 — 25 条</summary>

- `core/adapters/tcp_adapter.py`
  - `TCPAdapter.connect_to_peer` — — 主动连接到 P2P 对等端。
- `core/device_agent_manager.py`
  - `DeviceAgentManager.register_agent_type` — — 注册新的设备 Agent 类型
  - `DeviceAgentManager.connect_all` — — 连接所有设备
- `core/device_orchestrator.py`
  - `DeviceOrchestrator.parallel_commands` T — 并行向多台设备发送命令。
  - `DeviceOrchestrator.sync_clipboard` T — 跨设备剪贴板同步。
- `core/device_registry.py`
  - `DeviceRegistry.project_to_contract` T — Project a registry-local record into the canonical ``RegisteredRuntimeDevice`` contract.
- `core/node_cognition_activation.py`
  - `evaluate_activation_eligibility` T — Evaluate whether *node_id* is eligible to be activated for *role*.
  - `transition_activation_state` T — Validate and apply an activation-state transition.
- `core/node_protocol.py`
  - `MessageRouter.send_request` — — 发送请求并等待响应
  - `ProtocolAdapter.to_android_format` — — 转换为 Android 端格式
  - `ProtocolAdapter.from_android_format` — — 从 Android 端格式转换
  - `ProtocolAdapter.to_websocket_format` — — 转换为 WebSocket 格式
  - `ProtocolAdapter.from_websocket_format` — — 从 WebSocket 格式转换
- `core/node_registry.py`
  - `NodeRegistry.register_node_class` — — 注册节点类（延迟实例化）
  - `NodeRegistry.start_health_monitor` T — 启动健康监控
  - `NodeRegistry.stop_health_monitor` — — 停止健康监控
  - `NodeRegistry.load_all_nodes` — — 加载所有节点，返回详细的加载报告
- `core/nodes/node_fabric_registry.py`
  - `NodeFabricRegistry.mark_offline_if_stale` T — 扫描所有节点，心跳超时的标记为 OFFLINE。返回被标记的节点 ID 列表。
  - `NodeFabricRegistry.list_by_capability` T — 返回具有指定能力的节点列表。
  - `NodeFabricRegistry.list_by_architectural_class` T — Return all nodes with the given :class:`NodeArchitecturalClass`.
  - `NodeFabricRegistry.expire_stale_capabilities` T — 从 CapabilityRegistry 中移除来源为 "node" 且超过 TTL 的节点能力条目。
- `core/target_device_validator.py`
  - `CanonicalValidationInput.from_legacy` T — Build a CanonicalValidationInput from legacy/compat caller data.
- `galaxy_gateway/agent_bridge.py`
  - `handoff_contract_from_envelope` T — Build a :class:`HandoffContract` from a TaskEnvelope (PR-1 helper).
- `galaxy_gateway/orchestrator/task_orchestrator.py`
  - `TaskOrchestrator.submit_dag_task` — — Execute a list of subtask objects as a TaskGraph DAG.
- `galaxy_gateway/ssot.py`
  - `udm_write_upsert` T — Perform a partial or full device state update through UnifiedDeviceManager.

</details>

<details><summary>能力、模型与执行路由 — 28 条</summary>

- `core/capability_assimilation.py`
  - `CapabilityAssimilationLayer.assimilate_from_node_info` T — Assimilate a :class:`~core.nodes.node_fabric_registry.NodeInfo`-compatible object.
  - `CapabilityAssimilationLayer.mark_stale_if_expired` T — Mark all nodes whose heartbeat is older than *heartbeat_ttl_secs* as STALE.
- `core/capability_bus.py`
  - `CapabilityBusRole.from_tool_name` T — Infer :class:`CapabilityBusRole` from a canonical tool name.
- `core/capability_enforcement_hardener.py`
  - `audit_capability_override` T — Record an explicit capability gate override with a mandatory audit token.
- `core/capability_graph_selection.py`
  - `explain_selection` T — Produce a human-readable explanation for why *record* was selected.
- `core/capability_runtime/capability_constraint.py`
  - `CapabilityConstraintFlags.has_any_constraint` T — Return ``True`` if at least one flag is set.
- `core/capability_runtime/capability_preference.py`
  - `CapabilityPreference.has_preference` T — Return ``True`` if any non-default preference is expressed.
- `core/concurrency_manager.py`
  - `ConcurrencyManager.run_with_concurrency` T — 带并发控制的任务执行
  - `ConcurrencyManager.run_with_lock` T — 带锁的任务执行
- `core/degraded_operation_envelope.py`
  - `envelope_summary` T — Produce a compact, projection-safe summary dict from a
- `core/execution/decision_executor.py`
  - `PolicyGate.check_action_level` T — Return True when the action level is at least ``assist``.
- `core/huggingface_model_manager.py`
  - `HuggingFaceModelManager.download_llm` — — 下载文本生成模型
  - `HuggingFaceModelManager.download_vlm` — — 下载视觉语言模型
  - `HuggingFaceModelManager.download_asr` — — 下载 ASR 模型（默认 faster-whisper-medium）
  - `HuggingFaceModelManager.download_embedding` — — 下载 Embedding 模型
- `core/model_topology/canonical_model_supply_state.py`
  - `NativeMultimodalCapabilityRegistry.register_many` T — Register multiple capability records.
- `core/model_topology/config_bridge.py`
  - `ConfigBridge.bridge_provider` T — Translate one ``LegacyLLMProviderSnapshot`` → ``NormalizedTopologyEntry``.
  - `ConfigBridge.bridge_node_api` T — Translate one ``LegacyNodeAPIEntry`` → ``NormalizedTopologyEntry``.
  - `ConfigBridge.extract_aggregator_hints` T — Extract aggregator / router semantic hints from a set of topology
- `core/model_topology/model_supply_graph.py`
  - `ModelSupplyGraph.edges_of_kind` T — 无说明
  - `ModelSupplyGraph.nodes_by_category` T — 无说明
  - `ModelSupplyGraph.nodes_by_provider` — — 无说明
- `core/model_topology/provider_inventory.py`
  - `ProviderInventory.unavailable_entries` T — 无说明
  - `ProviderInventory.top_by_quality` T — 无说明
  - `ProviderInventory.top_by_speed` T — 无说明
  - `ProviderInventory.top_by_composite` — — 无说明
- `core/remote_execution_mode_resolver.py`
  - `ModeResolutionResult.as_remote_execution_mode` T — Return the resolved mode as a :class:`RemoteExecutionMode` enum.
- `core/unified/capability_resolver.py`
  - `CapabilityResolver.resolve_by_tag` T — Return validated contracts whose tags include *tag*.

</details>

<details><summary>智能体、认知与记忆 — 23 条</summary>

- `core/agent/policy_loader.py`
  - `reload_policies` T — 强制重新从磁盘加载所有策略文件。
- `core/agent_manifest.py`
  - `AgentManifest.create_multi_step_agent` T — 创建多步骤顺序执行 Agent
- `core/cognitive/cognitive_activation_budget.py`
  - `ActivationBudget.is_narrow` T — Return True when breadth mode is narrow (passive/silent).
  - `ActivationBudget.is_moderate` T — Return True when breadth mode is moderate (liminal).
  - `ActivationBudget.is_broad` T — Return True when breadth mode is broad (manifest).
- `core/cognitive/cognitive_execution_policy.py`
  - `CognitiveExecutionHint.is_manifest` — — Return True when the cognitive region is manifest.
  - `CognitiveExecutionHint.is_liminal` — — Return True when the cognitive region is liminal.
  - `CognitiveExecutionHint.is_passive` — — Return True when the cognitive region is passive / silent.
- `core/cognitive/liminal_dynamics.py`
  - `LiminalDynamics.can_transition_to_manifest` T — Return *True* if the system has dwelt long enough in liminal.
- `core/cognitive/long_term_memory.py`
  - `LongTermMemory.retrieve_entry` T — Retrieve the full :class:`LongTermMemoryEntry` dict or *None*.
- `core/cognitive/memory_bias_layer.py`
  - `MemoryBias.is_continuity` T — Return True when posture is continuity-seeking.
  - `MemoryBias.is_retrieval` T — Return True when posture is retrieval-seeking.
  - `MemoryBias.is_novelty` T — Return True when posture is novelty / low-memory.
- `core/cognitive/state_interpreter.py`
  - `StateInterpreter.interpret_snapshot` T — Interpret a pre-computed state snapshot dict (no lock needed).
  - `StateInterpreter.last_region` T — The most recently derived region (thread-safe read).
- `core/continuum/return_engine.py`
  - `ReturnEngine.force_return` T — Force an immediate hard return to formless, bypassing all checks.
- `core/continuum/temporal_engine.py`
  - `DwellGuard.remaining_ms` T — Milliseconds remaining until the dwell requirement is satisfied.
  - `TemporalEngine.smoothed_signals` T — Read-only snapshot of the current EMA-smoothed signals.
- `core/e2e_orchestrator.py`
  - `compile_and_run_dag` T — Compile a list of subtask objects into a :class:`~core.task_graph.TaskGraph`
- `core/orchestration/lifecycle.py`
  - `LifecycleManager.is_cancelled` T — Return True if *task_id* or *group_id* is in the cancel registry.
  - `LifecycleManager.finalise_plan` T — Thin delegation to _finalise_plan_lifecycle logic.
- `core/orchestration/state.py`
  - `SessionMemoryManager.record_turn` T — Append a conversation turn to *session_id*'s history.
- `core/vector_backend.py`
  - `_QdrantBackend.add_document_vector` — — 带向量的索引（Qdrant 专用）

</details>

<details><summary>语音、桌面在场与感知 — 9 条</summary>

- `core/desktop_presence_runtime.py`
  - `DesktopPresenceRuntime.run_source_recovery_cycle` T — PR-31: Run a source recovery cycle on the shell-owned source registry.
- `core/duplex_presence_bridge.py`
  - `DuplexPresenceBridge.presence_handle` T — 常驻在场句柄;未开启时为 None。
- `core/multimodal/perception_source_registry.py`
  - `PerceptionSourceRegistry.mark_inactive` T — Mark a source as no longer delivering signal.
  - `PerceptionSourceRegistry.mark_degraded` T — Mark a source as degraded but potentially still usable.
  - `PerceptionSourceRegistry.sources_by_type` T — Return all records with the given ``source_type``.
- `core/perception/desktop_perception_store.py`
  - `DesktopPerceptionStore.take_fresh_system_audio_for_autoinject` T — 取一段「新鲜且未被自动注入消费过」的**系统播放声**。
- `core/streaming_speech.py`
  - `IncrementalSpeaker.spoke_anything` T — 无说明
- `core/voice_duplex_session.py`
  - `DuplexSession.next_event` T — 取一条事件;超时返回 None。供不想用异步迭代的调用方。
- `core/voice_loop.py`
  - `VoiceLoop.process_once` T — 处理单次音频输入（非流式）。

</details>

<details><summary>配置、启动、安全、扩展与通用基础件 — 14 条</summary>

- `core/canonical_task.py`
  - `CanonicalTaskRuntime.list_allocation_records` T — Return per-task allocation truth records for operator/runtime surfaces.
- `core/config_service.py`
  - `ConfigService.is_provider_ready` T — Return ``True`` if *provider* is enabled and has an API key.
- `core/reliability_contract/retry_policy.py`
  - `RetryPolicy.has_retries` T — Return ``True`` if this policy defines more than one attempt.
- `core/unified/command_envelope.py`
  - `CommandEnvelope.make_cancel` T — Create a CANCEL envelope targeting *task_id*.
  - `CommandEnvelope.make_interrupt` T — Create an INTERRUPT envelope targeting *task_id*.
  - `CommandEnvelope.is_cancel` T — Return ``True`` if this envelope carries a cancel or interrupt verb.
- `core/unified/idempotency.py`
  - `IdempotencyStore.record_failed` T — Mark *key* as FAILED (allows future re-submission of same key).
- `core/unified/release_gate.py`
  - `ReleaseGate.require_enabled` T — Assert that *flag* is enabled; raise if not.
- `core/unified/state_schema.py`
  - `TaskState.add_judge_record` — — Append a Judge decision to the history.
  - `TaskState.mark_verified` — — Mark an item as passed.
  - `TaskState.resolve_failure` — — Remove a failure point (on retry success).
  - `TaskState.set_goal` — — Set the user goal (Interpret step).
  - `TaskState.set_phase` — — Move to the next JudgeLoop phase.
- `launcher/nodes.py`
  - `equivalent_legacy_command` T — 给出这条新命令对应的**老**命令写法。

</details>

<!-- END GENERATED -->
