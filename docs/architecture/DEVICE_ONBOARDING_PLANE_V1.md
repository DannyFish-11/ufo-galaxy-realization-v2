# 设备接入平面 V1(Device Onboarding Plane)

> 状态:设计 + 实现基线 · 所有者:`core/device_onboarding/`
> 前置:`unified_device_registration_runtime_participation_v1.md`(UDM 为唯一写权威)、
> `CANONICAL_DEVICE_IDENTITY_CONTRACT.md`(身份 ≠ 在线)、`REGISTERED_RUNTIME_DEVICE_CONTRACT.md`
> (唯一对外单设备读契约)、`DISTRIBUTED_SUBJECT_CONTRACT_V1.md`(有界相对主体)、
> `MESH_MEMBERSHIP_CONTRACT.md`。
>
> 本文**不另立**任何设备模型、在线态或能力表。它回答的是上面这些契约之间缺的那一段:
> **一台设备怎么从"被看见"走到"成为成员、能被智能体使用",并且尽量不需要人。**

---

## 0. 一句话

中心智能体 + 若干有界相对主体组成的分布式系统里,**协议层(AIP v3)与网络层(自建 tailnet + NATS)
已经铺好**;设备接入平面把各种来源发现的设备,经过**统一词汇 → 候选 → 接入路径 → UDM/UCM 登记 →
驱动解析 → 能力上总线 → 智能体工具 / 面板**这一条链,变成系统成员。能自动的全自动;必须人在场的
(物理配网码、新主体上的确认、执行一条命令)明确告诉人做什么,其余交给智能体。

---

## 1. 现状核对(代码证据)

下面每一条都是在本仓里核实过的,不是推测。

### 1.1 已经有、方向正确的

| 层 | 实现 | 说明 |
|---|---|---|
| 设备身份与状态写权威 | `core/unified/device_manager.py`(UDM) | `register_device` 一次登记,自动:能力上 CapabilityBus(`device__<id>__<cap>`)、同化进能力图、同步 CapabilityAuthority、登记为 NATS Worker、喂给设备解析平面 |
| 连接与在线态权威 | `core/unified/connection_manager.py`(UCM) | `UCM_CONNECTION_AUTHORITY`;`get_presence_view()` 是在线/可路由的权威投影 |
| 单设备读契约 | `contracts/registered_runtime_device.py` | 已有 `platform` / 细分 `device_type` / `form_factor` / `execution_model`(full_runtime_host · partial_runtime_device · command_oriented · observer_telemetry · **adapter_bridged_device**)/ `attached_via_adapter` + `bridge_id` |
| 设备→驱动 | `registry/device_node_map.yaml` + `core/device_node_resolver.py` + `core/node_activation_policy.py` + `launcher/launcher_adapter` | 按 AIP 细分类型 → 传输 → 能力 解析到节点,按需拉起 |
| 传输 | `core/aip_transport.py` + `core/adapters/` | 同一条 AIP v3 消息走 WS / Tailscale P2P / MQTT / TCP / UDP / BLE |
| 消息总线 | `core/nats_bus.py` | 核心组件;无外部 NATS 时自起内嵌,有 Tailscale 时绑 100.x |
| 网络 | 自建 headscale(`deploy/headscale`、`core/headscale_join.py`、`core/tailnet_*`) | 配对即发进网钥匙;设备列表与节点表对账;移除即收回 |
| 发现 | `core/lan_discovery.py`(mDNS)、`core/ha_bridge.py`(Home Assistant) | |
| 扩展能力 | `github__install`(智能体可用)、`core/mcp_gateway.py`(自造 MCP 工具) | |

### 1.2 断点(每条都会在本设计里被消掉)

| # | 断点 | 证据 | 后果 |
|---|---|---|---|
| G1 | **细分类型在进 UDM 时被截断** | `android_bridge.py` 把 `android_phone` 转 `UnifiedDeviceType` 失败 → `ANDROID`;`ssot.py` 取下划线前一段 | 解析器按 `android_phone` 建表,拿到的是 `android`:**真实注册的设备一台都解析不到驱动**(实测 `android/windows/iot → None`) |
| G2 | 能力词汇不统一 | 手机上报 `gui_read`(小写)/`tap`,映射表写 `GUI_READ`;解析器按原样比集合 | 能力匹配这条路同样走不通 |
| G3 | 智能体看不见设备 | `_collect_tools` 只收 MCP/SKILL/NODE,不收 `CapabilitySource.DEVICE`;`resource__list` 里从没登记过设备;节点能力表为空 | 智能体没有任何设备工具 |
| G4 | 发现 ≠ 接入 没有区分 | `lan_discovery` 直接以 `iot`+在线 写 UDM | 附近的投屏盒子与已接入的成员长得一样;同一台手机两个 id |
| G5 | 在线态只认 WebSocket | UCM `register_connection` 必须有 WebSocket;HA 设备、NATS worker、tailnet 节点的在线各记各的 | "在线"有 4 个来源,UCM 名为权威、实为半个 |
| G6 | UDM 只在内存 | `UnifiedDeviceManager._devices` 无持久化 | 重启后被桥接的成员消失,要等来源再推一次 |
| G7 | 并行设备表 | 面板花名册读 `core.routes._shared.registered_devices`(兼容缓存,只有 REST 注册会写);MasterBrain 另有 `_workers` | 面板上看不到经 WS 连上的手机手表;Go edge worker 不进 UDM |
| G8 | 闲置零件 | `MeshAutoEnrollmentService` 零调用;`mcp_gateway.handle_capability_gap` 零调用;Serial/DBus/CAN 只有发送适配器、没有发现;Node_71 的 SSDP 未接线 | 设计好的能力没有入口 |
| G9 | 智能家居不在统一映射里 | HA 实体只靠 `metadata.control_via` 旁路指向 Node_27 | 解析平面、面板、智能体各自认不出它是"经桥接的设备" |
| G10 | 配对入口不在面板 | 面板源码没有任何 `/api/v1/pair/*` 调用 | 配对码只能手敲接口拿 |

---

## 2. 统一模型:一个中心,多个相对主体

全系统只有这一套设备分类,取值在 `core/device_onboarding/taxonomy.py` 的 `DevicePosition`。它**只说给模型和人听**:
派给谁由模型看设备自己报的动作决定,准不准做由在线、名册、权限过滤,没有一行代码按位置分支
(`tests/test_device_onboarding_taxonomy.py` 守着这条)。

| 位置 | 例子 | 怎么认出来 | 有对话窗口 | 进 tailnet | 讲 AIP v3 |
|---|---|---|---|---|---|
| **中心主体** | 跑着中心智能体的那台电脑 | 它自己 | 有(面板) | 是 | 原生 |
| **有界相对主体** | 手机(自带本地模型、循环、执行);跑着桥接 Agent 载体的电脑 | 登记时报完整运行时,或自述里 `hosts_agent` 有值 | 手机有,电脑载体没有 | 是 | 原生 |
| **成员** | 手表、只跑客户端的电脑、树莓派、edge worker | 自己讲 AIP v3、按指令做事 | 手表有,其余没有 | 是 | 原生 |
| **被接入设备** | 灯、插座、Matter、投屏、打印机 | 有 `bridge_id` | 没有 | 否 | 由桥代讲 |
| **只观测设备** | 纯传感器 | 只有传感类能力 | 没有 | 视情况 | 视情况 |

**有没有对话窗口是另一件事**,和位置互不推导。不另加声明,由设备已有的两项推出(`taxonomy.has_window`):
能把问题摆到人面前并交回回答(`answers_decisions`),或会显示自己发起的请求的进度(`shows_request_progress`)。

- 有窗口的设备(电脑面板、手机、手表)上说的话,进**同一条对话主线**,共用一份上下文;回答只回到说话的那个窗口。
- 没有窗口的设备只提供能力和状态,由中心来协调。
- 手机打开跨设备以后,是带着自己那一整套(本地模型、循环、执行)作为一个整体接进来的;关掉以后上下文交还给它,
  它自己接着跑。

还有几样东西名字像分类、其实说的是别的,不与上表重复,保留:`execution_model`(设备能跑到什么程度,位置由它推出)、
`ParticipantTier`(此刻能不能承接执行)、`core.mesh` 的 `DeviceRole`(感知 / 动作 / 在场,能力标签)、
`core.cross_device_policy` 的 `DeviceRole`(一件任务里谁发起、谁执行)、`NodeParticipantKind`(节点不是设备)、
`DeviceProfileClass`(设备有没有明说能跑 Agent)、`DeviceType` / `AIPDeviceType`(硬件是什么,只用来找驱动)。

**桥(bridge)**:一个跑在某台成员上、一边讲厂商协议一边讲 AIP v3 的适配者。被接入设备在 UDM 里
`bridge_id = "<桥类型>:<桥实例>"`(如 `ha:192.168.1.20:8123`),下行命令由桥执行。

---

## 3. 统一词汇(`core/device_onboarding/taxonomy.py`)

所有登记路径在**同一处**(`UDM.register_device` 入口)做归一化,不要求每个调用方记得做。

### 3.1 设备类型三件套

| 字段 | 取值 | 来源 |
|---|---|---|
| `device_type`(已有) | `UnifiedDeviceType` 粗类:android/windows/linux/iot… | 保持兼容,所有既有消费者照旧 |
| `aip_device_type`(新增) | `AIPDeviceType` 细分:android_phone / android_wear / linux_raspberry / iot_generic… | 调用方原值 → 元数据提示 → 由粗类+形态推导 |
| `form_factor`(新增) | phone / watch / desktop / laptop / tv / embedded / server… | 由细分类型推导 |

解析器、`from_udm_device`、面板都读 `aip_device_type`,不再依赖被截断的粗类(消 G1)。

### 3.2 能力两层

| 字段 | 含义 | 例子 |
|---|---|---|
| `capabilities`(已有) | 设备自报的**动作级**名字,原样保留,下行派发用 | `tap`、`screenshot`、`turn_on` |
| `capability_classes`(新增) | 归一后的**能力类**,路由/解析/面板用 | `GUI_WRITE`、`INPUT_TOUCH`、`HOME_POWER` |

能力类 = AIP v3 `DeviceCapability` 全部名字(大写) + 本仓侧扩展的 `HOME_*`(被接入设备的执行器类,
AIP 位图里没有):`HOME_POWER / HOME_LIGHT / HOME_CLIMATE / HOME_COVER / HOME_LOCK / HOME_MEDIA /
HOME_SENSOR / HOME_SCENE / HOME_VACUUM`。映射表是一张声明式字典(同义词 → 能力类),新增设备只需加词,
不改代码。解析器按能力类大小写不敏感匹配(消 G2)。

> `HOME_*` 暂不进 AIP 位图(那需要三仓同步改 Kotlin);被接入设备不在手机/手表上跑,不受影响。

### 3.3 传输

新增 `transport` 字段(解析器第二匹配路径本就读它,之前 UDM 里没有):`websocket` / `nats` /
`home_assistant` / `mdns` / `matter` / `ssdp` / `adb` …

---

## 4. 生命周期:候选 → 成员

```
   发现来源 ──observe()──► 候选(Candidate) ──join()──► 成员(Member) ──remove()──► 已移除
      │                     │  new                       │  UDM 登记(身份)
      │                     │  needs_human ◄─┐           │  UCM 在线(通道)
      │                     │  joining       │           │  驱动解析/拉起
      │                     │  ignored       │           │  能力上总线
      │                     │  failed ───────┘           │  Mesh 编入
      └── 已是成员 → 只刷新在线(不产生候选)                └── 花名册持久化
```

* **候选(`CandidateLedger`,持久化)**:"附近有这么个东西"。**不进 UDM、不进能力平面**,所以不会
  被路由、不会被当成已接入(消 G4)。
* **成员**:经某条接入路径成功后才写 UDM。
* **花名册(`MemberRoster`,持久化)**:记"谁是我的成员、怎么接入的、桥是谁"。进程启动时把成员
  以**离线**身份回灌 UDM(身份 ≠ 在线),等来源推在线时再亮(消 G6)。
* **去重/认领(identity link)**:观测到的东西先按强标识找已有成员:mDNS TXT 里的 `device_id`、
  HA `entity_id`、tailnet 节点名、Worker id、同一 IP。命中就只刷新成员在线,不产生候选
  (消"同一台手机两个 id")。

候选状态:`new`(可自动接入)、`needs_human`(需要人做一件具体的事,附说明)、`joining`、`joined`、
`ignored`(人说不要,之后再看见也不再打扰)、`failed`(附原因)。

---

## 5. 在线态:UCM 通道化(消 G5)

UCM 保持为**唯一**在线权威,但不再只认 WebSocket。新增 **presence 通道**:

| 通道 | 谁报 | 何时算在线 |
|---|---|---|
| `websocket` | 既有 `register_connection` | 不变 |
| `bridge` | HA 桥 / 其他桥 | 实体状态非 unavailable/unknown |
| `nats` | 走 NATS 可达的**设备**(接入平面不写这条 —— worker 不是设备) | 心跳在 TTL 内 |
| `tailnet` | headscale 对账 | 节点 online |
| `lan` | mDNS/SSDP | 广播仍在 |
| `local` | 本机串口 / 蓝牙 / CAN 扫描(`local_buses.py`) | 串口还插着;蓝牙已连接;CAN 口 up |

API:`UCM.report_presence(device_id, channel, online, *, routable=None, detail=None)`。
`get_presence_view()` 合并:WS 通道逻辑与之前**逐字一致**;无 WS 时取其他通道里最近的一条。
`is_device_connected()` 语义不变(仍只表示有 WS 句柄),新增 `is_present()` 表示"任一通道在线"。

---

### 5.1 UCM 是连接权威 —— 规范入口此前从没登记过

实测(真网关 + 真客户端):规范设备入口 `/ws/device/{id}` 注册成功后,**从不**把连接登记进 UCM,
只有旧的 `websocket_handler` 做过。于是 UCM 眼里没有任何手机/手表/电脑:派发就绪闸判「传输不在」
(`V3_SLOT_BLOCKED`)、`UCM.send_to_device` / `send_command_and_wait` 找不到设备。同时 `device__*` 派发走的是
`core.device_communication.device_comm`,它的 `connect()` 全仓无人调用,每次都「设备未连接」,外层却报成功。

现在:注册/重连成功 → `UCM.register_connection`/`reconnect_patch`;断开 → `mark_offline`(旧连接晚关不会把
新连接判离线);设备回 `command_result` → `UCM.resolve_command_response`;`device__*` 经
`UCM.send_command_and_wait` 下发,成功与否取设备回包。

## 6. 接入路径(Join Path)注册表 —— 可插拔、可复用

每条路径是一个类,声明:

```python
class JoinPath(Protocol):
    name: str
    human_step: HumanStep   # none | approve | physical_code | confirm_on_device | run_command
    def can_handle(self, cand: Candidate) -> bool: ...
    async def join(self, cand: Candidate, ctx: JoinContext) -> JoinOutcome: ...
```

`JoinOutcome` 要么是 `joined(device_id)`,要么是 `needs_human(说明 + 所需输入的结构化描述)`,
要么是 `failed(原因)`。**新增一种设备 = 新增一条路径类 + 注册一行**,服务本身不改。

V1 内置路径(`core/device_onboarding/join_paths.py`,顺序即优先级):

| 路径 | 处理 | 人要做什么 | 结果角色 |
|---|---|---|---|
| `matter_via_ha` | 局域网里可配网的 Matter 设备(`_matterc`) | **物理配网码**(贴纸/二维码),经 HA WS `matter/commission` | 经 HA 建好实体 → 被接入 |
| `galaxy_peer` | 开着本系统 App、还没配对的手机/手表(`_galaxy*`);tailnet 里不属于任何成员的节点 | **在那台设备上输入配对码**(一次性、10 分钟) | 主体或成员 |
| `ha_flow` | HA 自己发现、等确认的集成 | 无字段的确认步自动推进;要 PIN/配对码时按 HA 表单告诉人填什么 | 集成建好后实体由 HA 桥接入 |
| `local_bus` | 插在主脑本机上的串口设备 / CAN 总线 | **同意**一次 | 被接入(`adapter_bridged_device`,transport=serial/canbus) |
| `remote_install` | 局域网里开着远程登录(`_ssh`)的电脑 | **给一次登录凭据**(只用这一次,不落盘) | 智能体装好客户端并配对;它自己连上来才成为成员 |
| `via_home_assistant` | 其他局域网设备(投屏、HomeKit、UPnP、蓝牙…) | 在 HA 已发现的流里找到它并推进;HA 没发现时说明去加哪个集成 | 同上 |

不走候选的几种:
* **HA 实体**:HA 桥镜像时直接以 `bridge_id=ha:<host>` 登记为被接入成员(HA 是人已配置的可信控制面)。
* **新电脑(带桌面)**:人要求邀请 —— `devices__invite(kind=laptop)` 给配对码和一条命令,
  它走和手机同一条配对链(见 §8.1),配对成功即成员。
* **无头 edge worker**:**不经接入平面**。`devices__invite(kind=worker)` 给的是"进网 + 起容器"两条命令 ——
  那是让它能上 NATS 总线;能上总线本身就是它的信任门。上线后由 MasterBrain
  (`_on_worker_event` → `register_worker`)收进**调度拓扑**,不进设备名册。
  理由:`galaxy.workers.*` 是消息分发层。worker 已经在收发消息了,事后再问"要不要接入它"没有意义;
  而且接入平面若去订阅,就把"设备 →(convergence)→ 发 worker 事件 → 调度器"这条单向边接成了环
  (worker 事件 → observe → 接入时 `register_device_from_dict` → 又发 worker 事件)。
  见 `core/device_onboarding/sources.py` 模块头。

**自动接入策略**(`GALAXY_ONBOARDING_AUTO`,默认 `none`):
`none` = 只有 `human_step=none` 的路径自动走;`approve` = 连"批准"类也自动;`off` = 全部等人/智能体。
物理码、设备上确认、执行命令、登录凭据这四类**永远不能自动**(不在 `AUTOMATABLE` 里)。

---

## 7. 驱动:解析 → 获取 → 回写(消 G1/G8/G9,接 MCP 与技能)

1. **解析**:成员登记后,解析平面用 `aip_device_type` → `transport` → `capability_classes` 查
   `device_node_map.yaml`。映射表补上:`transport: home_assistant → Node_27_SmartHome(shared)`。
   原生讲 AIP 的主体/成员(手机、手表)**不需要驱动**,解析为空是正确结果,标 `native`。
2. **获取**(没有接入路径的候选,智能体发起 `devices__acquire_driver`):
   1. 智能体给出的 GitHub 链接 → 经 `github__install` 同一个安装器装上 MCP 服务;
   2. 或 `generate=true`:`mcp_gateway.handle_capability_gap` 让模型写一个 MCP 驱动(沙箱测试后加载、
      经 NATS 广播给所有成员)。生成代码属于高风险,**必须在手表上批准**(fail-closed)。
3. **绑定**:`devices__bind_driver(candidate, tool)` 把某个 MCP 工具认作这台设备的驱动,以
   `bridge_id = "mcp:<工具>"` 接入为被接入成员;之后 `devices__invoke` 经 `mcp_gateway.execute_tool` 下行,
   非读操作在 guided 档先在手表上问。
4. **先找已装的**:`devices__acquire_driver` 不给链接也不要求生成时,先在已装的 MCP 工具(MCP 服务
   列出的工具 + 从 GitHub 装的)里按名字/描述/标签与设备信息(名称、类型、SSDP Server 头、型号)的重合度
   排序返回,智能体确认后再 `bind_driver`(`core/device_onboarding/drivers.py`)。
5. **按种类复用**:每绑定一次就记下「这一种设备 → 这个工具」(`onboarding_drivers.json`,持久化)。
   之后发现同一种设备,它就有一条专门的接入路径 `known_mcp_driver`(排在所有泛化路径前面),
   人点个头就接入(`GALAXY_ONBOARDING_AUTO=approve` 时自动)。「同一种」按来源给的型号信息判断;
   说不清型号的(只知道 unknown/iot)**不记** —— 猜错等于拿一台设备的驱动去控另一台。

   关于 **MHS(Model Hardware Standard)**:MCP 的硬件侧对应物,至今没有公开规范/SDK/schema
   (判断见 `docs/EXTERNAL_AGENT_FRAMEWORK_EVALUATION.md` 第 ④ 节)。它开源之后接入路径之一就是 MCP ——
   在这里就是多一种驱动来源:桥前缀 `mhs:` 在 `BRIDGE_INVOKERS` 注册一行、获取步骤多一个来源,
   候选、成员、在线、智能体工具都不变。

---

## 8. 智能体工具(`devices__*`,消 G3)

内联工具族(与 `ask_human__`、`home__` 同一模式),不把几百个 `device__<id>__<cap>` 灌进上下文:

| 工具 | 作用 |
|---|---|
| `devices__list` | 成员(按角色分组、在线、能力类、桥、是否能发起)+ 候选(来源、要人做什么) |
| `devices__join` | 接入一个候选;需要人时返回具体要做的事,并可推到手表 |
| `devices__ignore` | 不再提示某个候选 |
| `devices__remove` | 移除成员:作废令牌、注销 UDM、清花名册、收回内网节点、从 Mesh 退出 |
| `devices__rename` | 给设备起名字,面板和对话里都用它 |
| `devices__invoke` | 调某台设备的一个动作:原生设备走 CanonicalDispatcher `device__…`(权限门照常);被接入设备走它的桥(HA → Node_27,自治档位审批照常) |
| `devices__clipboard` | 把一台的剪贴板放进另一台(`from`、`to`;电脑写 `computer`)。内容不进对话,只回成没成、几个字 |
| `devices__invite` | 邀请新设备:手机/手表给一次性配对码;笔记本(`laptop`)给一条带配对码的命令(§8.1);只跑代码的无头机器(`worker`)给进内网 + 启动 edge worker 两条命令;`this_computer` 把它自己所在的电脑带进内网,要登录时给出登录页 |
| `devices__acquire_driver` / `devices__bind_driver` | 见 §7 |

`home__*`(智能家居按名字控制)保留:它是被接入设备里最常用的一类的便捷入口,底层与
`devices__invoke` 走同一条 Node_27 路。

### 8.1 新笔记本怎么接进来(相对主体,不是第二个大脑)

**不用 Windows MCP。** 仓库早就把那条路停掉了(`windows_client/windows_mcp_server.py` 导入即报错),
唯一的 Windows 执行路径是 `windows_aip_client.py → WindowsExecutionArbiter`(系统 API → UIA → GUI → VLM)。
MCP 是本机 stdio 协议,要操作另一台笔记本,还得自己再解决网络、鉴权、在线状态 —— 而这些配对链全都有。
另一台笔记本没有三态、没有模型:它是主脑的**手和眼**(`partial_runtime_device`),
怎么做、要不要问人,由主脑决定。

和手机/手表**同一条配对链**:

```
你:「把我的笔记本接进来」
智能体 devices__invite{kind: laptop} → 一次性配对码 + 一条命令(在对话里说给你)
笔记本上:python windows_client/windows_aip_client.py --pair 7KQ2MX --gateway http://主脑:端口
  ├─ POST /api/v1/pair/claim   → 能力令牌(签给这台笔记本的 id)+ 按可达性排好的连接地址 + tailnet 钥匙
  ├─ 有 tailscale 且没登录任何网 → 用钥匙自己进自建内网(已在别的网里的不动)
  └─ 凭据存本机(%APPDATA%/Galaxy/device.json);设备 id 第一次生成后固定
对话里自动出现:「笔记本「书房」配对好了,正在连过来。」
笔记本 → /ws/device/<id>  device_register 带令牌 → 入口核验 → UDM(身份)+ UCM(连接)
对话里自动出现:「「书房」连上了,现在可以让我操作它。」
智能体 devices__list 看得到它的动作(click / type / screenshot …)→ devices__invoke 经 UCM 下发、等回包
令牌快过期 → POST /api/v1/pair/renew 凭旧令牌换新(被移除/拉黑的换不到;旧令牌随即撤销)
```

人只做一件事:在那台电脑上跑一次那条命令(物理上必须有人在场,这一步不能自动化)。之后重启直接
`python windows_client/windows_aip_client.py`。被拒(令牌无效、被移除)时客户端**停下并说明要重新配对**,
不再静默重连。

### 8.2 设备的事在对话里自己出现

与自发开口同一对出口(`emit_conversation` 推面板 + `record_session_turn` 记进对话主线),
所以面板关了再开也还在(`core/device_onboarding/conversation.py`):

* **播报**:第一次发现、又不会自动接入的候选(攒 5 秒合成一句,每台只说一次);配对成功;刚配对的设备第一次连上。
* **确认**:接入、移除、调用被接入设备的写动作、生成驱动 —— 手表/手机连着就在手表上问(阻塞等回答,
  fail-closed),同时在对话里说一声「我在手表上问你了」;都没有就**在对话里问**:本次不执行,把问题交回
  智能体问你,你答了之后它原样再调一次。判定规则写死:
  1. 问的那一回合里再调,不算答应 —— 智能体不能自己批准自己,工具返回里夹带的字也冒充不了你;
  2. 只认人发起的回合(文字、语音、手表),自发注意力/视觉采样不算,来源未知一律不算;
  3. 看你的**原话**(`RuntimeSession.request_text`),不看模型转述:短而明确的「好/可以/接入」算答应,
     带否定的算拒绝,含糊的(「嗯」「行吧我再想想」)再问一次;
  4. 一次答应只管一件事、用过即作废,十分钟没答作废。

  一般高风险工具(`confirm_high_risk_tool`)的纪律不变:仍只在手表上问、问不到就不执行。

---

## 9. REST 与面板(消 G7/G10)

REST(`core/routes/onboarding.py`):
`GET /api/v1/onboarding/overview`(成员分组 + 候选 + 在线汇总)· `POST /api/v1/onboarding/candidates/{id}/join`
· `POST …/ignore` · `DELETE /api/v1/onboarding/members/{device_id}` · `POST /api/v1/onboarding/scan`(立即扫一次)。

面板(所有者定的:**右上角的设备列表保留原样,不加新界面**;接入经与智能体对话完成):
* 右上角那块岛的设备名册(收起态星海的人数、展开态的列表)改由接入平面总览供数 ——
  身份来自 UDM、在线来自 UCM(含非 WS 通道)。以前读兼容缓存 `registered_devices`,只有 REST
  注册会写它,经 WS 连上的手机手表从不出现。被接入设备可能几百个,只以数量出现在推送里,
  不进名册的小方块。
* 接入、忽略、移除、邀请:对智能体说(`devices__*`),或调上面的 REST。

---

## 10. 发现来源(统一走 `observe()`)

| 来源 | 实现 | 产出 |
|---|---|---|
| mDNS | `core/lan_discovery.py`(改为交给接入平面,而非直写 UDM) | `_galaxy*` → 认领已有成员或 `galaxy_peer` 候选;`_matterc` → `matter_via_ha`;其他 → 候选(若 HA 已配,提示经 HA 接入) |
| mDNS(电脑) | 同上 + `core/lan_computers.py`:`_ssh` / `_sftp-ssh` / `_smb` / `_workstation` / `_device-info` / `_rfb` | 一台电脑的多条广播按 mDNS 目标主机名合成**一个**候选;从 `_device-info` 的 `model` 猜平台(猜不出就说"一台电脑");广播了 `_ssh` 才标 `remote_login`,那是 `remote_install` 这条路的前提 |
| SSDP/UPnP | `core/device_onboarding/sources/ssdp.py`(新,轻量;Node_71 的实现在节点层,core 不能反向依赖) | 电视、路由器、DLNA、打印机 → 候选 |
| Home Assistant 实体 | `core/ha_bridge.py`(镜像时交给 `ha_entity` 路径) | 被接入成员 |
| HA 已发现的集成 | `sources/ha_flows.py`(轮询 `GET /api/config/config_entries/flow`) | `ha_discovered_flow` 候选 |
| headscale 未归属节点 | `core/tailnet_membership.annotate` 的 `tailnet_only` | `galaxy_peer` 候选(签配对码) |
| 配对成功 | `core/routes/pairing.py` | 直接成员(配对本身就是人在场的确认) |
| 串口 | `core/device_onboarding/local_buses.py`:pyserial `list_ports`,没装时读 Linux sysfs `/sys/class/tty` | USB 转串口 / Arduino / ESP32 → `local_bus` 候选(身份按板子的 VID:PID:序列号,换口插还是它) |
| 蓝牙(D-Bus) | 同上:`busctl --json call org.bluez / …ObjectManager GetManagedObjects`(系统总线,可用 `GALAXY_BLUEZ_DBUS_ADDRESS` 指到别处) | `org.bluez.Device1` → 候选,经 HA 的 bluetooth 集成接入 |
| CAN | 同上:`/sys/class/net/*/type == 280`;接口 up 时被动监听 `GALAXY_ONBOARDING_CAN_LISTEN_S` 秒(只收不发)记下报文 ID | 每条总线一个 `local_bus` 候选,附总线上出现过的报文 ID |

插在主脑本机上的三类设备接入后是 `adapter_bridged_device` 成员,传输记为 `serial` / `canbus`,
本机路径放在 `transport_target`。**登记不等于会说它的协议**(Arduino 自定义指令、Modbus、CANopen、J1939……),
登记后智能体按能力 `serial_io` / `canbus` 去找驱动。

---

## 10.3 智能体远程把客户端装上(`remote_install`)

**省掉的是"人去敲命令",不是"那台电脑同意"。** 这条路要两个前提,都由人给:

1. 那台电脑自己开着远程登录(Mac:系统设置 → 共享 → 远程登录;Windows:可选功能 → OpenSSH 服务器;Linux 多半已开);
2. 人把登录凭据给一次(用户名 + 密码或私钥)。

齐了之后由 `core/device_onboarding/remote_install.py` 走完:

```
校验主机指纹 → 体检(uname / hostname / python / DISPLAY)→ SFTP 传客户端
→ 远端执行 device_client --pair … --install-autostart → nohup 起在后台
```

几条不能松的:

* **主机指纹先过**(`core/ssh_host_keys.py`)。第一次连记下并告诉人,之后对不上就拒 ——
  局域网里冒充那台电脑骗走密码的路必须先堵上,否则这条"方便"本身就是个洞。
  指纹不对时**一条命令都不会执行,凭据不会发出去**。
* **凭据只用这一次**:不落盘、不进日志(`_redact`),随函数栈消失。
* **远端命令里每一段插值都经 `shlex.quote`**。
* **装得了什么如实说**:Linux / macOS 能传过去直接跑;Windows 的执行层是
  `WindowsExecutionArbiter`(依赖本机组件),现在**不能**这样远程装 —— 那时回一条
  给人执行的命令,不假装装好了。认不出系统就拒,不猜。
* **装完配对完 ≠ 成员**:成员身份仍由它自己连上主脑时经配对链产生(`core/routes/pairing.py`),
  接入平面按地址认领它。这一步只报"手上这步做完了"。

---

## 11. Mesh 编入(接上 `MeshAutoEnrollmentService`)

成员接入完成时调用 `on_device_registered(device_id, roles=…)`,角色由能力类推导(感知:相机/麦克风/
传感器;执行:GUI_WRITE/INPUT_*/HOME_*;在场:通知/屏幕);UCM 下线时 `on_device_lost`。

---

## 12. 安全

* 候选不进能力平面:没接入的东西不会被路由、不会被智能体调用。
* 人在场的三类步骤(物理码、设备上确认、执行命令)不能被任何配置自动化。
* 被接入设备的写动作仍经 Node_27 权限白名单 + 自治档位(guided 下在手表上问)。
* 生成驱动代码必须人批准;安装第三方 MCP/技能沿用 `github__install` 的既有审计。
* `devices__remove` 同时收回 tailnet 身份,丢失的设备不能再进网。
* 配对端点(`claim`、`renew`)是**自带凭证**的:凭证是一次性配对码 / 签给本设备的旧令牌,由端点自己核验。
  它们只在 `core.auth.SELF_AUTHENTICATING_ENDPOINTS` 定义一次,HTTP 中间件与 `require_auth` 依赖都读它。
  此前豁免只写在中间件里,路由上的 `Depends(require_auth)` 又把它 401 回去 —— 鉴权默认开启时,
  手机、手表、电脑一台都配不上。`/api/v1/pair/card`(签发配对码)与其余配对操作仍要主人的令牌。
* 对话里的确认规则见 §8.2;它只用于设备接入平面自己的确认,不放宽一般高风险工具。

---

## 13. 配置

| 键 | 默认 | 说明 |
|---|---|---|
| `GALAXY_ONBOARDING_ENABLED` | true | 接入平面总开关 |
| `GALAXY_ONBOARDING_AUTO` | none | 自动接入到哪一级(off / none / approve) |
| `GALAXY_ONBOARDING_SCAN_INTERVAL_S` | 60 | 轮询类来源(HA 集成、SSDP、tailnet)的周期 |
| `GALAXY_ONBOARDING_STATE_DIR` | `data/` | 候选账本与花名册的位置 |
| `GALAXY_ONBOARDING_SERIAL` / `_BLUETOOTH` / `_CAN` | true | 本机串口 / 蓝牙 / CAN 发现各自的开关 |
| `GALAXY_ONBOARDING_CAN_LISTEN_S` | 1.0 | 每次扫描时在 up 的 CAN 口上被动监听多久(0 = 不听,最多 10) |
| `GALAXY_BLUEZ_DBUS_ADDRESS` | 空(系统总线) | BlueZ 所在 D-Bus 的地址(主脑在容器里时用) |
| `GALAXY_SSH_STRICT_HOST_KEYS` | false | 严格模式:连"第一次见"的机器也拒,指纹须事先录入 |

---

## 14. 扩展配方

* **新设备种类**:taxonomy 加同义词 → 若需要驱动,映射表加一行(或让智能体获取驱动后自动回写)。
* **新发现来源**:写一个把原始信息转成 `Observation` 的函数,调 `get_onboarding_service().observe()`。
* **新接入方式**:写一个 `JoinPath` 类,`register_join_path()` 一行。
* **新桥**:桥把设备以 `bridge_id=<type>:<instance>` 交给接入平面,并把下行命令实现为一个节点/MCP;
  `devices__invoke` 按 `bridge_id` 前缀路由,在 `BRIDGE_INVOKERS` 里注册一行。

---

## 15. 不在 V1 内(明确说明)

* 手机/手表**在设备上弹窗确认加入**:需要两个 App 各加一个界面;V1 用"设备上输入配对码"完成同样的确认。
* 协调者迁移(电脑关机时手机接管协调):所有者确认用不上,不做。
* Windows MCP:不作为接入笔记本的方式(理由见 §8.1)。已经在跑某个 MCP 服务的设备,仍可用 `devices__bind_driver` 把它当驱动。
* `HOME_*` 进 AIP 位图:需三仓同步。
* 串口 / CAN 上的具体协议(Modbus、CANopen、J1939 解码等):发现和登记已做,协议由驱动提供,V1 不内置。
* Windows 的远程安装:SSH 能登进去,但执行层依赖 Windows 本机组件,还不能远程装 —— 如实回一条命令给人。
* macOS 远程装完后,桌面操作仍要人在那台机器上点一次「允许辅助功能 / 录屏」—— 苹果的硬性要求,绕不过。
