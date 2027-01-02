/**
 * 面板自己的类型。
 *
 * 相位契约**不在这里重新定义** —— 它的唯一定义处是 core/phase_contract.py,
 * 由 scripts/gen_ts_types.py 生成 TS。这里只 re-export,让面板代码有一个
 * 统一的入口,而不是每个文件各自去找那份生成文件。
 */
export type {
  Lifecycle,
  RenderPhase,
  RenderPosture,
  PerceptionModality,
  ModalityState,
  ModalityView,
  PerceptionView,
  AmbientAction,
  ExecutionChainView,
  HybridExecutionView,
  ThinkingLocusView,
  LiminalActivity,
  RuntimeDomain,
} from '@contract';

/** 三态在面板上的展示词汇。后端线上传的是 static,展示上叫 silent。 */
export type Phase = 'silent' | 'liminal' | 'manifest';

/** SSE 的锁步状态。取值域与 core/routes/chat.py 的 LOCKSTEP_STATES 一致。 */
export type LockstepState = 'engaged' | 'off' | 'degraded';

/** 为什么是这个锁步状态。与 LOCKSTEP_REASONS 一致。 */
export type LockstepReason =
  | 'no_speaker'
  | 'disabled_by_config'
  | 'no_first_sentence'
  | 'mid_stall'
  | '';

/** 连着 / 看得到它在网里但没和智能体连着(App 没开)/ 不在。派得了活的只有第一档。 */
export type DeviceState = 'online' | 'seen' | 'offline';

/** 一台设备。数据来自后端 core/device_onboarding/board.py。 */
export interface DeviceRow {
  readonly id: string;
  readonly name: string;
  /** computer / phone / watch / carrier / worker / home / device —— 画哪一枚图标 */
  readonly kind: string;
  readonly state: DeviceState;
  /** 现在经哪条路连着:local / lan / tailnet / internet / bus;空串 = 没连着或说不清 */
  readonly path: string;
  /** 在私有网络里:出门也连得上 */
  readonly away: boolean;
  /** 电量百分数;null = 它没报 */
  readonly battery: number | null;
  /** 此刻在它上面做的每一件;空 = 闲着 */
  readonly doing: readonly string[];
  /** 距上次报到多少秒;null = 从没报到过(与 0 是两件事) */
  readonly lastSeenS: number | null;
}

/** 智能体此刻手上的一件事。 */
export interface WorkRow {
  readonly id: string;
  /** 你的原话(或计划的目标) */
  readonly title: string;
  /** 正用着哪几台(设备 id);空 = 只在中心自己做 */
  readonly devices: readonly string[];
  /** 做完几步、一共几步(of = 0:没有定好的步数) */
  readonly steps: number;
  readonly of: number;
  /** 正停着,等你点头或回答 */
  readonly waiting: boolean;
}

/**
 * 一张记忆卡片 = 一个根上连续三天的切片。
 *
 * `weight` 是这三天的浓淡 [0,1]。**0 与 null 必须分开**:
 * 0 = 确实什么都没发生;null = 这三天没有留下可读的记录(不知道)。
 * 卡面上前者是空,后者是虚线空心。
 */
export interface MemoryCard {
  readonly id: string;
  /** 用户起的名字;空串 = 没起名,显示时段本身 */
  readonly title: string;
  readonly from: string;
  readonly to: string;
  readonly weight: number | null;
  readonly turns: number;
  /** 这三天进来过哪些模态 */
  readonly modalities: readonly string[];
  /** 逐段浓度,画卡面中段那条「图」;weight 为 null 时是空数组 */
  readonly profile: readonly number[];
}

/** 一条对话消息。 */
export interface Turn {
  readonly id: string;
  readonly role: 'user' | 'agent';
  readonly text: string;
  /** 还没被念出来、因此还没上屏的那一截(锁步) */
  readonly pending: string;
  readonly attachments: readonly Attachment[];
  readonly streaming: boolean;
  /** 边说边核核出来的修订(core/live_check.py):原句划掉、跟一句更正 / 标「未核实」 */
  readonly revisions?: readonly Revision[];
}

/**
 * 一句话核出来的结论。当场核的**只有不是「证实」的才会来** —— 证实了就不改;
 * 事后对着原文核实了的**猜想**会来一条 `supported`(core/live_check_late.py),画成「已核实」。
 * 面板按 `original` 在气泡里找到那句(不靠偏移:done 的全文经过边界过滤,与流出的字未必逐字对齐)。
 */
export interface Revision {
  readonly seg: number;
  readonly original: string;
  readonly verdict: 'refuted' | 'unverified' | 'supported';
  readonly note: string;
  readonly source: string;
}

export interface Attachment {
  readonly kind: 'image' | 'file' | 'screen' | 'link';
  /** 图本身;历史里读回来的没有(图不写盘),只说有几张。 */
  readonly src?: string;
  readonly name: string;
  readonly note: string;
}

/** 一个整档开关。它管着一片配置键,而不是一个键。 */
/**
 * 一档整档开关。
 *
 * **这个形状由后端说了算** —— `GET /api/config/bundles` 现算出来什么就是什么。
 * 面板不许自己再存一份「哪一档管哪些键」:那样同一个事实两处各存,迟早一处说开、
 * 另一处说关,而且没人看得见。这四档之前确实在面板里写死过,连「管几个键」都是
 * 手抄的数字,点一下只翻一个本地变量、不发任何请求。
 *
 * 后端的 `key_count` **不搬到这里** —— 界面上已经不显示那个数字了(它不影响任何
 * 决定)。搬一个没人渲染的字段进来,就是又一处「看着接上了、其实没用上」。
 */
export interface Bundle {
  readonly key: string;
  readonly name: string;
  readonly note: string;
  /** 这一档的主键 —— 开合由它说了算,写回也写它 */
  readonly primary: string;
  /**
   * 主键当前的值(字符串,后端原样给)。
   *
   * **不预先压成布尔。** `GALAXY_AUTONOMY` 是 safe / guided / autonomous 三档,
   * 压成布尔会把中间那档吞掉 —— 这个仓库为「三态被当成布尔」栽过一次。
   */
  readonly value: string;
  readonly type: string;
  /** select 型才有。有它就说明这一档不是两态的。 */
  readonly options?: readonly string[];
  /** 有几个键被手动改得偏离了默认 —— >0 时档位显示为「有 N 项手改过」 */
  readonly overrides: number;
  /**
   * 这一档的主键在后端不存在。
   *
   * 出现它就说明档位接到了一个不存在的东西上。**必须画得出来** ——
   * 否则界面上是一个永远关着、点了也没反应的开关。
   */
  readonly unwired: boolean;
  /**
   * 翻这一档会写的键里,有的**改了要重启才生效**(读取点在启动时)。
   * 后端从 `core/routes/config_restart.py` 现算;面板只负责在这一档旁边说出来,不另存一份。
   */
  readonly restartRequired?: boolean;
  /** 多态那枚小牌子的中文档名(取值 → 中文),来自 core/routes/config_labels.py;没有就原样画取值 */
  readonly optionLabels?: Readonly<Record<string, string>>;
}


/**
 * 本机模型档位(A/B/C/D)在面板上的样子。
 *
 * **档位不是开关,是四选一。** 它和上面那四档整档开关放在同一个浮层里,但形状
 * 不同:开关问「开不开」,档位问「用哪一套」。压成一个循环按钮(点一下 A→B→C→D)
 * 也不行 —— 那样人看不见有几档,更看不见哪几档这台机器根本跑不动。
 *
 * 唯一定义处是 core/model_catalog.py 的 `_TIERS`,经 `GET /api/v1/models/catalog`
 * 出来。面板不许自己再存一份档位表。
 */
export interface ModelTier {
  /** 'A' | 'B' | 'C' | 'D' —— 不写死成联合类型:目录里加一档,面板要跟着显示出来 */
  readonly key: string;
  readonly label: string;
  readonly desc: string;
  /** single = 一个模型全包;composite = 感知位 + 推理位两个模型 */
  readonly kind: string;
  /** 这一档真正会加载的型号 */
  readonly activeTags: readonly string[];
  /**
   * 这台机器装不装得下这一档。
   *
   * **`unknown` 与 `ok` 必须分开**:硬件没探到时是 unknown。当成 ok 的话,面板
   * 把「不知道」画成「能跑」,而人是照着这个画面选档的。聚合规则在后端
   * (core/routes/models.py::_tier_fit),不在这里 —— 判据跟着渲染代码走的话,
   * 换个界面就得重写一遍,两处迟早给出不同答案。
   */
  readonly fit: 'ok' | 'no_gpu' | 'insufficient_vram' | 'unknown';
  /** 为什么装不下,后端给的原话;fit 为 ok 时是空串 */
  readonly fitReason: string;
  /** 是哪几个型号卡住的 */
  readonly blockedBy: readonly string[];
}

/** 档位这一栏的整体状态。current 为空串 = **还没拉到**,不是「没有档位」。 */
export interface TierView {
  readonly current: string;
  readonly tiers: readonly ModelTier[];
  /** 感知位/推理位当前各是哪个型号,从当前档的 slots 里取,只读展示 */
  readonly slots: readonly { readonly role: string; readonly model: string }[];
}

/**
 * 阈限态预演的一步(WS `type="rehearsal"`,后端 core/rehearsal_panel_push.py)。
 *
 * 预演是**落手之前**的推演:写状态的工具一律模拟,只读工具直通真实派发(那一步
 * `simulated` 为 false)。所以这里画出来的每一步,除了标明「真查了」的,都**没有
 * 碰过真实世界** —— 界面上必须把这句话说出来,否则人会以为它已经动手了。
 */
export type RehearsalStepKind =
  | 'attempt_start'
  | 'validation_reject'
  | 'tool_simulated'
  | 'attempt_done';

export interface RehearsalStep {
  readonly step: RehearsalStepKind;
  /** 第几条路子(从 1 起) */
  readonly attempt: number;
  /** 这一步涉及的工具名;不涉及工具的步骤是空串 */
  readonly tool: string;
  /** true = 模拟;false = 只读工具真查了一次 */
  readonly simulated: boolean;
  /** 走了几步、其中几步是真查的(只在 attempt_done 上有) */
  readonly steps: number;
  readonly real: number;
  /** 动手前还缺什么(只在 attempt_done 上有,后端已截断;空串 = 不缺) */
  readonly missing: string;
  /** 推演的是哪件事(只在 attempt_start 上有,后端已截断) */
  readonly task: string;
}
