/**
 * 面板的状态。
 *
 * 一份状态,一处改,订阅者收通知 —— 没有框架,也不需要框架。
 * 刻意做成**不可变替换**:每次 patch 产生新对象,于是"这一帧和上一帧
 * 有没有变"是可判定的,不必靠深比较猜。
 */
import type {
  Bundle,
  DeviceRow,
  LockstepReason,
  LockstepState,
  MemoryCard,
  Phase,
  RehearsalStep,
  RenderPosture,
  TierView,
  Turn,
  WorkRow,
} from './types';
import type {
  ConfigItem,
  GitHubAddon,
  GitHubAddonStatus,
  Hearing,
  IsolatedResult,
  PendingApproval,
  NearbyDevice,
  PrivateNetwork,
  PanelSelf,
  UserProvider,
  VendorCheck,
  VendorPage,
} from './transport';

export interface HudState {
  /** 连上后端了没有。false 时下面的东西全是上一次的残值或空态 */
  readonly connected: boolean;
  /**
   * 后端认下的会话 id。空串 = **还没有过一轮对话**,不是「会话不存在」——
   * 历史、记忆卡片、喂文件都按它去问,面板自己编一个的话问出来永远是空的。
   */
  readonly sessionId: string;
  /**
   * 正在写隐私状态(POST 在飞)。**这不是「停没停」** —— 停没停的唯一权威是
   * posture 帧里的 `perception.privacy_paused`,每一帧都带着,由渲染那侧直接读。
   *
   * 这里只记「按钮按下去了、还没回来」,用来把按钮压住免得连点写两遍。
   *
   * 曾经这里存的是 `privacyPaused: boolean | null`,由启动时问一次 HTTP 拿到。
   * 那是**同一个事实两处各存**:别处(托盘、命令行、另一台设备)按停之后,帧里
   * 说停了、四条通路画成 paused,而这个按钮还写着「暂停感知」—— 一个界面同时
   * 给出两个互相矛盾的答案,而且没人看得见。
   */
  readonly privacyBusy: boolean;
  /**
   * 后端每帧算好的双轴渲染契约。**这是"此刻"的唯一权威**。
   *
   * null = 从没收到过。**不要拿它和"全零"混为一谈** —— 没收到过和
   * 收到了一份全零的姿态是两件事,前者不该画任何东西。
   */
  readonly posture: RenderPosture | null;
  /** 契约里这一帧缺了哪些字段。非空 = 后端漂了,不是正常降级 */
  readonly postureDrift: readonly string[];
  /** 展示用的三态。由 posture.lifecycle 推,posture 缺席时是 silent */
  readonly phase: Phase;

  readonly lockstep: LockstepState;
  readonly lockstepReason: LockstepReason;
  /**
   * 面板自己发起的那一轮还在跑。发送键这时变成停止键 —— 请求进行中没有停止键,
   * 是「停」这件事此前在面板上完全不存在的那一半原因。
   */
  readonly chatBusy: boolean;

  /**
   * 左栏那叠卡片。null = **还没拉到**(或后端不认识这条会话),与「这条线上一张
   * 卡都没有」是两件事 —— 后者画成空态是对的,前者画成空态是在骗人。
   */
  readonly cards: readonly MemoryCard[] | null;
  /** 窗口起点:眼前那五张是 cards[start .. start+VISIBLE) */
  readonly start: number;
  /** 抽出来的那张的下标;-1 = 没有抽出任何一张,整叠归位 */
  readonly drawn: number;
  /** 左栏收窄了没有 */
  readonly slim: boolean;

  readonly turns: readonly Turn[];
  readonly devices: readonly DeviceRow[];
  /** 智能体此刻手上的事 */
  readonly works: readonly WorkRow[];
  readonly bundles: readonly Bundle[];
  /**
   * 本机模型档位(A/B/C/D)。null = **还没拉到**,与「没有档位」是两件事 ——
   * 前者浮层里那一行画成「读取中」,后者才该说「这台机器没有本机档位」。
   */
  readonly tiers: TierView | null;
  /** 换档时后端报回来的「这一档缺什么依赖」。空数组 = 不缺;必须画出来。 */
  readonly tierGaps: readonly string[];
  /** 全部设置那 332 个键。null = **还没拉到**,与「一个键都没有」是两件事。 */
  readonly config: readonly ConfigItem[] | null;

  /**
   * 用户自己声明的模型端点。null = **还没拉到**,与「一条都没加过」是两件事 ——
   * 前者要说「后端没接上」,后者要说「填一个地址就行」。画成同一个空白,用户
   * 会以为自己加过的东西丢了。
   */
  readonly userProviders: readonly UserProvider[] | null;
  /** 本体自己是谁、用的哪个容器运行时。null = 还没问到(与「没有容器运行时」是两件事) */
  readonly self: PanelSelf | null;
  /**
   * 后端认哪些协议。空数组 = 还没拉到 —— 那时协议牌一个都不画,而不是画一个
   * 猜出来的 openai。猜出来的那一颗会让人以为「只支持这一种」。
   */
  readonly userProviderProtocols: readonly string[];
  readonly userProvidersBusy: boolean;
  /** 上一次操作的结果(后端拒绝的那句人话,或验证结论)。空 = 没有要说的。 */
  readonly userProviderNotice: string;

  /**
   * 从 GitHub 接进来的项目。null = **还没拉到**,与「一个都没接过」是两件事 ——
   * 同 userProviders 那条理由:画成同一个空白,人会以为自己接过的项目丢了。
   */
  readonly githubAddons: readonly GitHubAddon[] | null;
  /**
   * 各家模型服务商的目录(配没配 / 型号 / 选路)。null = **还没拉到**,与「一家都没有」是两件事 ——
   * 前者要说「后端没接上」。拉不到时细调页照旧列出全部裸键,不让任何键因此无处可填。
   */
  readonly vendors: VendorPage | null;
  readonly vendorsBusy: boolean;
  /** 上一次保存/清除的结论(后端拒绝的那句人话)。空 = 没有要说的。 */
  readonly vendorNotice: string;
  /** 本次面板会话里各家试调的结论。只记结论,不记密钥。 */
  readonly vendorChecks: Readonly<Record<string, VendorCheck>>;
  /** 正在试调的那一家的 id。空串 = 没有。 */
  readonly vendorChecking: string;
  /**
   * 安装策略(会不会先问人、名单是什么、token 配没配)。null = 还没拉到。
   *
   * **这份只能由后端给。** 面板自己按环境变量推会成为第二处权威,判定规则改一次
   * 两边就分家 —— 而"界面说会问我、实际没问"是最坏的那种不一致。
   */
  readonly githubAddonStatus: GitHubAddonStatus | null;
  readonly githubAddonsBusy: boolean;
  /** 上一次安装/移除的结论(后端那句人话)。空 = 没有要说的。 */
  readonly githubAddonNotice: string;
  readonly settingsOpen: boolean;
  /** 正在拉或正在写。用来把保存按钮压住,免得连点写两遍。 */
  readonly configBusy: boolean;

  /**
   * 最近一次阈限态推演的步骤(WS `rehearsal` 帧)。空数组 = 这一轮没有推演,整段不画。
   * 发下一句话时清空 —— 上一件事的推演挂在下一件事旁边,人会以为是在推演新的这件。
   */
  readonly rehearsal: readonly RehearsalStep[];

  /**
   * 真相链补跑后仍没收口的结果。null = **还没拉到**,与「一条都没有」是两件事 ——
   * 前者要说「后端没接上」,后者整段不画。
   */
  readonly isolated: readonly IsolatedResult[] | null;
  /** 还排着队、没到补跑时间的条数 */
  readonly isolatedPending: number;
  readonly isolatedBusy: boolean;
  /** 上一次「再试一次 / 知道了」的结论。空 = 没有要说的。 */
  readonly isolatedNotice: string;
  /** 自己从 REST 来登记、等主人同意的设备。null = **还没拉到**(要说「后端没接上」),[] = 一台都没有(整段不画)。 */
  readonly nearbyDevices: readonly NearbyDevice[] | null;
  readonly nearbyBusyId: string;
  /** 私有网络。null = 还没问到 */
  readonly network: PrivateNetwork | null;
  /** 正在改名 / 移除的那一台;空 = 没有 */
  readonly mineBusyId: string;
  readonly mineNotice: string;
  /** 上一次「接入 / 不接入」的结论。空 = 没有要说的。 */
  readonly nearbyNotice: string;

  /** 等人批准的操作(core/approval_gate.py)。null = **还没拉到**,[] = 一条都没有(整段不画)。 */
  readonly approvals: readonly PendingApproval[] | null;
  readonly approvalsBusy: boolean;
  /** 上一次「批准 / 不要」的结论。空 = 没有要说的。 */
  readonly approvalsNotice: string;

  /** 在不在听他说话、听到了什么。null = 还没收到过(不画成「关着」) */
  readonly hearing: Hearing | null;

  /** 右上那块岛展开了没有 */
  readonly islandOpen: boolean;
  /** 底下两个浮层,同一时刻最多开一个 */
  readonly popover: 'feed' | 'settings' | null;
}

export const VISIBLE_CARDS = 5;

export const initialState: HudState = {
  connected: false,
  sessionId: '',
  privacyBusy: false,
  posture: null,
  postureDrift: [],
  phase: 'silent',
  lockstep: 'off',
  lockstepReason: '',
  chatBusy: false,
  cards: null,
  start: 0,
  drawn: -1,
  slim: false,
  turns: [],
  devices: [],
  works: [],
  bundles: [],
  tiers: null,
  tierGaps: [],
  config: null,
  userProviders: null,
  self: null,
  userProviderProtocols: [],
  userProvidersBusy: false,
  userProviderNotice: '',
  vendors: null,
  vendorsBusy: false,
  vendorNotice: '',
  vendorChecks: {},
  vendorChecking: '',
  githubAddons: null,
  githubAddonStatus: null,
  githubAddonsBusy: false,
  githubAddonNotice: '',
  settingsOpen: false,
  configBusy: false,
  rehearsal: [],
  isolated: null,
  isolatedPending: 0,
  isolatedBusy: false,
  isolatedNotice: '',
  nearbyDevices: null,
  nearbyBusyId: '',
  network: null,
  mineBusyId: '',
  mineNotice: '',
  nearbyNotice: '',
  approvals: null,
  approvalsBusy: false,
  approvalsNotice: '',
  hearing: null,
  islandOpen: false,
  popover: null,
};

type Listener = (next: HudState, prev: HudState) => void;

export class Store {
  #state: HudState;
  #listeners = new Set<Listener>();

  constructor(initial: HudState = initialState) {
    this.#state = initial;
  }

  get state(): HudState {
    return this.#state;
  }

  /** 打一个补丁。返回是否真的变了 —— 没变就不通知,省掉一整轮重绘。 */
  patch(part: Partial<HudState>): boolean {
    const prev = this.#state;
    let changed = false;
    for (const k of Object.keys(part) as (keyof HudState)[]) {
      if (!Object.is(prev[k], part[k])) {
        changed = true;
        break;
      }
    }
    if (!changed) return false;
    this.#state = { ...prev, ...part };
    for (const fn of this.#listeners) fn(this.#state, prev);
    return true;
  }

  subscribe(fn: Listener): () => void {
    this.#listeners.add(fn);
    return () => this.#listeners.delete(fn);
  }
}

/** 窗口起点夹到合法范围。卡少于一屏时恒为 0。 */
export function clampStart(start: number, total: number): number {
  const max = Math.max(0, total - VISIBLE_CARDS);
  return Math.min(Math.max(0, start), max);
}
