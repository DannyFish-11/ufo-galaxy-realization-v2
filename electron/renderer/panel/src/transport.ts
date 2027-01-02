/**
 * 跟后端的两条线。
 *
 * **此刻的状态一律走 WS 的 `payload.render`** —— 那是后端每帧算好的双轴
 * 渲染契约(core/phase_contract.py 的 RenderPosture),也是唯一的权威。
 *
 * 同一份负载里还有 `payload.phase`(压扁成三档的字符串)和 `payload.posture`
 * (一维遗留投影)。它们与 render 讲的是同一件事 —— **这里只读 render**,
 * 另外两个当不存在。同一个事实读两处,迟早会出现两处不一致而没人发现。
 */
import type { RenderPosture } from './types';
import type { Bundle, DeviceRow, DeviceState, LockstepReason, LockstepState, MemoryCard, ModelTier, Phase, RehearsalStep, RehearsalStepKind, Revision, TierView, Turn, WorkRow } from './types';

import '../../live_socket.js';

// ── 每一条 HTTP 请求都有期限 ─────────────────────────────────────────────────
//
// 以前这里的 fetch 一条期限都没有。后端事件循环被一件同步的事占住时(真机日志里见过一批请求
// 同一毫秒一起完成、各自 5–7 秒),或者后端被硬杀、连接没断干净,请求就一直挂着 —— 面板上那一块
// 永远停在「正在拉」,设置里的按钮永远是压下去的。现在:
//
//   * 读(GET):20 秒没回音就放弃;网络抖一下(后端正在重启、连接被复位)**再试一次**。
//     读是幂等的,多问一次没有代价。
//   * 写:60 秒。**不重试** —— 不知道上一次到没到,重发可能就是做两遍。
//   * 本来就慢的那几样(换档要驱逐 / 拉模型、装 GitHub 项目、喂文件、重跑没收口的步骤、
//     对话流):不设期限,由它们自己的「停」和进度说话。
const READ_MS = 20_000;
const WRITE_MS = 60_000;
const NO_LIMIT = 0;
const RETRY_GAP_MS = 600;

async function fetchT(url: string, init: RequestInit = {}, ms: number = READ_MS): Promise<Response> {
  const once = async (): Promise<Response> => {
    if (ms <= 0) return fetch(url, init);
    const ctrl = new AbortController();
    const timer = window.setTimeout(() => ctrl.abort(), ms);
    try {
      return await fetch(url, { ...init, signal: ctrl.signal });
    } finally {
      window.clearTimeout(timer);
    }
  };
  try {
    return await once();
  } catch (err) {
    if ((init.method ?? 'GET').toUpperCase() !== 'GET') throw err;
    await new Promise((r) => window.setTimeout(r, RETRY_GAP_MS));
    return once();
  }
}

/** RenderPosture 该有的字段。少一个就是**契约漂移**,不是正常降级。 */
const POSTURE_FIELDS = [
  'lifecycle', 'previous_lifecycle', 'transition_kind', 'transition_seq',
  'last_transition', 'continuum_phase',
  'is_returning', 'next_phases', 'liminal_activity', 'simulation',
  'local_chain', 'cross_device_chain', 'perception',
  'hybrid_execution', 'acting', 'stop_key', 'pathway', 'thinking_locus', 'runtime_domain',
  'motion', 'intensity', 'form_signature', 'spatial_presence', 'texture_hint',
  'presence_intensity', 'coherence', 'ambiguity', 'collapse_tendency',
  'retreat_tendency', 'stability', 'source', 'degraded', 'degrade_reason',
] as const;

export interface PostureFrame {
  readonly posture: RenderPosture;
  /** 这一帧缺了哪些字段。空 = 完整 */
  readonly missing: readonly string[];
}

/** 主轴 → 展示词汇。后端线上传 static,面板上叫 silent。 */
export function toPhase(lifecycle: string): Phase {
  if (lifecycle === 'manifest') return 'manifest';
  if (lifecycle === 'liminal') return 'liminal';
  return 'silent';
}

function readPosture(raw: unknown): PostureFrame | null {
  if (!raw || typeof raw !== 'object') return null;
  const o = raw as Record<string, unknown>;
  const missing = POSTURE_FIELDS.filter((f) => !(f in o));
  // 缺字段照样往上送 —— 把漂移**暴露成事实**,而不是补上默认值让它看起来正常。
  // 补默认值的话面板会拿着假数据画图,而那正是最难查的一类毛病。
  return { posture: o as unknown as RenderPosture, missing };
}

/** 在不在听他说话、听到了什么(`core/voice_ears.py`)。 */
export interface Hearing {
  readonly on: boolean;
  /** quiet 在听 / hearing 有人在说 / writing 说完了在写成字 / dead 开着但一点声音都没有 / paused 感知暂停着 */
  readonly phase: 'off' | 'opening' | 'quiet' | 'hearing' | 'writing' | 'dead' | 'paused';
  /** 此刻声音多大,0–4 格 */
  readonly level: number;
  /** 说到这儿的半句。整句作为一轮对话另外来 */
  readonly words: string;
  /** 开不了、收不到是为什么 */
  readonly why: string;
}

const HEARING_PHASES = ['off', 'opening', 'quiet', 'hearing', 'writing', 'dead', 'paused'] as const;

function readHearing(o: Record<string, unknown>): Hearing | null {
  const phase = HEARING_PHASES.find((p) => p === o['phase']);
  if (!phase) return null;
  return {
    on: o['on'] === true,
    phase,
    level: typeof o['level'] === 'number' ? o['level'] : 0,
    words: typeof o['words'] === 'string' ? o['words'] : '',
    why: typeof o['why'] === 'string' ? o['why'] : '',
  };
}

export interface PresenceHandlers {
  onHearing?(now: Hearing): void;
  onOpen?(): void;
  onClose?(): void;
  onPosture?(frame: PostureFrame): void;
  onTurn?(role: 'user' | 'agent', text: string, final: boolean): void;
  /** 设备清单、手上的事变了。来自 WS 的 `panel_feed` 帧。 */
  onDevices?(rows: readonly DeviceRow[], works: readonly WorkRow[]): void;
  /** 阈限态预演走了一步。来自 WS 的 `rehearsal` 帧(见 types.ts 的 RehearsalStep)。 */
  onRehearsal?(step: RehearsalStep): void;
  /**
   * 等人批准的操作变了。来自 WS 的 `approvals` 帧 —— **只有摘要、没有令牌**(那条 WS 不带鉴权);
   * 收到就去 `GET /api/v1/approvals` 拉一遍(带鉴权,有令牌)。
   */
  onApprovals?(count: number): void;
  /**
   * 一轮结束之后才核出来的修订(对着查到的原文核;core/live_check_late.py)。来自 WS 的 `revise` 帧,
   * 带会话号;面板按原句在那条会话最近的回答里找到那句,原地划掉 / 标「已核实」。
   */
  onLateRevise?(sessionId: string, revs: readonly Revision[]): void;
}

const REHEARSAL_KINDS: readonly RehearsalStepKind[] = [
  'attempt_start',
  'validation_reject',
  'tool_simulated',
  'attempt_done',
];

/**
 * 读一帧预演。认不出的步骤**丢掉**,不猜成别的 —— 猜错一步,人看到的就是一段
 * 没发生过的推演。
 */
export function readRehearsal(raw: unknown): RehearsalStep | null {
  if (!raw || typeof raw !== 'object') return null;
  const o = raw as Record<string, unknown>;
  const step = REHEARSAL_KINDS.find((k) => k === o['step']);
  if (!step) return null;
  return {
    step,
    attempt: typeof o['attempt'] === 'number' ? o['attempt'] : 0,
    tool: typeof o['tool'] === 'string' ? o['tool'] : '',
    // 缺省按「模拟」算:把一次模拟画成真查,比反过来更误导。
    simulated: o['simulated'] !== false,
    steps: typeof o['steps'] === 'number' ? o['steps'] : 0,
    real: typeof o['real'] === 'number' ? o['real'] : 0,
    missing: typeof o['missing'] === 'string' ? o['missing'] : '',
    task: typeof o['task'] === 'string' ? o['task'] : '',
  };
}

/**
 * `/ws/desktop-presence` 的连接。**断了会自己回来,死了看得出来** —— 连接本身交给面板与覆盖层
 * 共用的那一份 `electron/renderer/live_socket.js`(保活 ping/pong、半开连接认得出来、连接超时、
 * 退避加抖动、收到第一帧才清零、网回来 / 窗口切回来立刻重连);这里只管把收到的帧分到各处。
 *
 * 以前这里自己写重连:没有保活(合盖再打开之后连接在浏览器这边仍是「开着的」,静息时后端本来
 * 就很少说话,于是面板看着正常、实际早就聋了),连上就清零退避(后端接下又立刻关掉时一秒撞好几次)。
 *
 * `clientId` 是这个面板实例的身份(每次打开随机生成一个)。它自己发起的那一轮,
 * 后端也会同步推到这条通道上给**别的**界面看 —— 而这里已经从 /chat/stream 的 SSE
 * 拿到了同样的字。认出自己的回声、不画第二遍,见 `#dispatch`。
 */
export class PresenceSocket {
  #h: PresenceHandlers;
  #clientId: string;
  #live: LiveSocketInstance;

  constructor(base: string, handlers: PresenceHandlers, clientId = '') {
    this.#h = handlers;
    this.#clientId = clientId;
    this.#live = new globalThis.LiveSocket(base.replace(/^http/, 'ws') + '/ws/desktop-presence', {
      onOpen: () => this.#h.onOpen?.(),
      onClose: () => this.#h.onClose?.(),
      onMessage: (msg) => this.#dispatch(msg),
    });
  }

  start(): void {
    this.#live.start();
  }

  stop(): void {
    this.#live.stop();
  }

  /** 没连着就立刻重连(不等退避);连着就探一下活着没有。 */
  kick(): void {
    this.#live.kick();
  }

  #dispatch(msg: unknown): void {
    if (!msg || typeof msg !== 'object') return;
    const m = msg as Record<string, unknown>;
    const payload = (m['payload'] ?? {}) as Record<string, unknown>;

    if (m['type'] === 'state_event') {
      const frame = readPosture(payload['render']);
      if (frame) this.#h.onPosture?.(frame);
      return;
    }
    if (m['type'] === 'rehearsal') {
      const step = readRehearsal(payload);
      if (step) this.#h.onRehearsal?.(step);
      return;
    }
    if (m['type'] === 'hearing') {
      const now = readHearing(payload);
      if (now) this.#h.onHearing?.(now);
      return;
    }
    if (m['type'] === 'approvals') {
      const pending = Array.isArray(payload['pending']) ? (payload['pending'] as unknown[]) : [];
      this.#h.onApprovals?.(pending.length);
      return;
    }
    if (m['type'] === 'revise') {
      const revs = (Array.isArray(payload['revisions']) ? (payload['revisions'] as unknown[]) : [])
        .map(readRevision)
        .filter((r): r is Revision => r !== null);
      if (revs.length) this.#h.onLateRevise?.(String(payload['session_id'] ?? ''), revs);
      return;
    }
    if (m['type'] === 'panel_feed') {
      const rows = readDevices(m['feed']);
      if (rows) this.#h.onDevices?.(rows, readWorks(m['feed']));
      return;
    }
    if (m['type'] === 'conversation') {
      // 自己发起的那一轮的回声:字已经从 SSE 画过了,再画一遍就是同一句话两个气泡。
      if (this.#clientId && payload['client_id'] === this.#clientId) return;
      const role = payload['role'] === 'user' ? 'user' : 'agent';
      this.#h.onTurn?.(role, String(payload['text'] ?? ''), Boolean(payload['final']));
    }
  }
}

export interface ChatHandlers {
  /**
   * 后端认下的会话 id。**必须接住** —— 历史、记忆卡片、补录都按它去问,
   * 面板自己编一个的话,问出来的永远是空的。
   */
  onSession?(sessionId: string): void;
  onDelta?(text: string): void;
  /** 作废已经流出去的内容。收到它就把这一轮清空重来。 */
  onReset?(): void;
  onLockstep?(state: LockstepState, reason: LockstepReason): void;
  /**
   * 这一轮说完了。``response`` 是后端在 done 帧里给的**完整答复**。
   *
   * 为什么需要它:锁步 `engaged` 时文字是跟着语音一句句放出来的,而这台机器上
   * 没有可用的发声器时,实测**一个 delta 都不会发** —— 整段答复只存在于 done
   * 帧的 response 里。只认 delta 的客户端会把整轮答复丢掉,画出一个空气泡。
   *
   * 所以 done 里的 response 不是"冗余的重复",是这条路上唯一到得了的那一份。
   *
   * ``stopped`` = 这一轮是被人叫停的(/api/v1/presence/stop)。那时回复本来就是空的,
   * 得说「停下了」,不能说成「后端什么都没给」—— 两件事的下一步完全不同。
   *
   * ``unknownActions`` = 叫停那一刻正在飞的操作(如 ``click(x=320, y=180)``)。**它们可能已经
   * 执行了** —— 不是失败,所以要说「不确定」,让人先看一眼屏幕、别盲目重试。
   */
  onDone?(response: string, stopped: boolean, unknownActions: readonly string[]): void;
  /**
   * 边说边核核出来一句不对(或查不到)。来自 SSE 的 `revise` 帧,done 帧里再带一份全量(`revisions`)。
   * 原句留着、划掉,后面跟一句更正 —— 所有者的决定是「留原文」。
   */
  onRevise?(rev: Revision): void;
  onError?(message: string): void;
}

/** 读一条修订。认不出的结论**丢掉** —— 把「查不到」画成「驳倒」,就是在替它下一个没有依据的结论。 */
export function readRevision(raw: unknown): Revision | null {
  if (!raw || typeof raw !== 'object') return null;
  const o = raw as Record<string, unknown>;
  const verdict =
    o['verdict'] === 'refuted' || o['verdict'] === 'unverified' || o['verdict'] === 'supported' ? o['verdict'] : null;
  const original = typeof o['original'] === 'string' ? o['original'] : '';
  if (!verdict || !original.trim()) return null;
  return {
    seg: typeof o['seg'] === 'number' ? o['seg'] : 0,
    original,
    verdict,
    note: typeof o['note'] === 'string' ? o['note'] : '',
    source: typeof o['source'] === 'string' ? o['source'] : '',
  };
}

/**
 * `POST /api/v1/chat/stream` 的 SSE。
 *
 * 用 fetch 而不是 EventSource:EventSource 只能 GET,而这条要带请求体。
 * 七种帧 —— phase / delta / reset / meta / lockstep / done / error。
 *
 * **phase 帧不读。** 此刻在哪一相,唯一权威是 WS 的 `payload.render`(见文件头)。
 * 这里曾经把 SSE 的 phase 也写进同一个状态位 —— 两路各有各的时序,于是那条线
 * 和岛会在两个相位之间来回跳一下,而且只在面板自己发起的那几轮里跳。
 */
export async function streamChat(
  base: string,
  body: Record<string, unknown>,
  h: ChatHandlers,
  signal?: AbortSignal,
): Promise<void> {
  const resp = await fetchT(base + '/api/v1/chat/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  }, NO_LIMIT);
  if (!resp.ok || !resp.body) {
    h.onError?.(`chat/stream ${resp.status}`);
    return;
  }

  const reader = resp.body.getReader();
  const dec = new TextDecoder();
  let buf = '';

  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });

    // SSE 以空行分帧。最后一段可能不完整,留在缓冲里等下一块。
    let cut: number;
    while ((cut = buf.indexOf('\n\n')) >= 0) {
      const chunk = buf.slice(0, cut);
      buf = buf.slice(cut + 2);
      const line = chunk.split('\n').find((l) => l.startsWith('data:'));
      if (!line) continue;
      let ev: Record<string, unknown>;
      try {
        ev = JSON.parse(line.slice(5).trim()) as Record<string, unknown>;
      } catch {
        continue;
      }
      switch (ev['type']) {
        case 'phase':
          break; // 见函数头:相位只认 WS 的 render
        case 'delta':
          h.onDelta?.(String(ev['text'] ?? ''));
          break;
        case 'reset':
          h.onReset?.();
          break;
        case 'lockstep':
          h.onLockstep?.(
            ev['state'] as LockstepState,
            (ev['reason'] ?? '') as LockstepReason,
          );
          break;
        case 'revise': {
          const rev = readRevision(ev);
          if (rev) h.onRevise?.(rev);
          break;
        }
        case 'done':
          for (const raw of Array.isArray(ev['revisions']) ? (ev['revisions'] as unknown[]) : []) {
            const rev = readRevision(raw);
            if (rev) h.onRevise?.(rev);
          }
          h.onDone?.(
            typeof ev['response'] === 'string' ? ev['response'] : '',
            ev['stopped'] === true,
            readActionSummaries(ev['unknown_actions']),
          );
          break;
        case 'error':
          h.onError?.(String(ev['error'] ?? ''));
          break;
        case 'meta': {
          // 后端在这里说「这轮记到哪条会话上了」。conversation_session_id 优先:
          // runtime_session_id 是这一次运行的 id,不是记忆挂靠的那条线。
          const sid = ev['session_id'];
          if (typeof sid === 'string' && sid) h.onSession?.(sid);
          break;
        }
        default:
          break; // 认不出来的帧:忽略,但不当成错误
      }
    }
  }
}

const DEVICE_STATES: readonly string[] = ['online', 'seen', 'offline'];

/** `panel_feed.devices` → 设备清单。null = 这一帧里没有这一项(后端没拼出来),不是「一台都没有」。 */
export function readDevices(raw: unknown): readonly DeviceRow[] | null {
  const nodes = obj(raw)['devices'];
  if (!Array.isArray(nodes)) return null;
  const now = Date.now();
  return nodes.map(obj).filter((o) => str(o['id'])).map((o) => ({
    id: str(o['id']),
    name: str(o['name']) || str(o['id']),
    kind: str(o['kind']),
    // 认不出来的当不在,不当在线
    state: DEVICE_STATES.includes(str(o['state'])) ? (o['state'] as DeviceState) : 'offline',
    path: str(o['path']),
    away: o['away'] === true,
    battery: typeof o['battery'] === 'number' ? Math.round(o['battery']) : null,
    doing: arr(o['doing']).map(String),
    lastSeenS: typeof o['last_seen'] === 'number' ? Math.max(0, (now - o['last_seen']) / 1000) : null,
  }));
}

/** `panel_feed.works` → 手上的事。 */
export function readWorks(raw: unknown): readonly WorkRow[] {
  return arr(obj(raw)['works']).map(obj).map((o) => ({
    id: str(o['id']),
    title: str(o['title']),
    devices: arr(o['devices']).map(String),
    steps: Number(o['steps']) || 0,
    of: Number(o['of']) || 0,
    waiting: o['waiting'] === true,
  }));
}


// ---------------------------------------------------------------------------
// 整档开关
// ---------------------------------------------------------------------------
//
// 「哪一档管哪些键、开合看哪个主键」的唯一定义处在后端
// (core/routes/config_schema_registry.py 的 CONFIG_BUNDLES)。这里只搬运。

function readBundle(raw: unknown): Bundle | null {
  if (!raw || typeof raw !== 'object') return null;
  const o = raw as Record<string, unknown>;
  const key = typeof o['key'] === 'string' ? o['key'] : '';
  if (!key) return null;

  const unwired = o['unwired'] === true;
  const opts = Array.isArray(o['options'])
    ? (o['options'] as unknown[]).filter((v): v is string => typeof v === 'string')
    : undefined;
  const rawLabels = o['option_labels'];
  const labels =
    rawLabels && typeof rawLabels === 'object'
      ? Object.fromEntries(
          Object.entries(rawLabels as Record<string, unknown>).filter(
            (e): e is [string, string] => typeof e[1] === 'string',
          ),
        )
      : undefined;

  return {
    key,
    name: typeof o['name'] === 'string' ? o['name'] : key,
    note: typeof o['note'] === 'string' ? o['note'] : '',
    primary: typeof o['primary'] === 'string' ? o['primary'] : '',
    // 主键不存在时后端不给 value —— 那时**不能补一个默认值**:补上之后界面就
    // 画出一个看着正常、其实什么都没接的开关。空串在渲染那侧被当成「没接上」。
    value: typeof o['value'] === 'string' ? o['value'] : '',
    type: typeof o['type'] === 'string' ? o['type'] : '',
    ...(opts && opts.length ? { options: opts } : {}),
    overrides: typeof o['overrides'] === 'number' ? o['overrides'] : 0,
    unwired,
    ...(o['restart_required'] === true ? { restartRequired: true } : {}),
    ...(labels && Object.keys(labels).length ? { optionLabels: labels } : {}),
  };
}

/** 拉一次档位。拉不到就返回 null —— **不返回空数组**:「没接上」和「一档都没有」是两件事。 */
export async function fetchBundles(base: string): Promise<readonly Bundle[] | null> {
  try {
    const resp = await fetchT(base + '/api/config/bundles', { headers: { Accept: 'application/json' } }, READ_MS);
    if (!resp.ok) {
      console.error('[hud] 拉档位失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as { bundles?: unknown };
    if (!Array.isArray(body.bundles)) return null;
    return body.bundles.map(readBundle).filter((b): b is Bundle => b !== null);
  } catch (err) {
    console.error('[hud] 拉档位失败:', err);
    return null;
  }
}

/**
 * 把一档设成某个值,返回后端**重新算过**的那一档。
 *
 * 刻意不在前端先乐观翻一下再对账:那样写失败时界面会停在一个后端并不认同的
 * 状态上,而这正是「看起来接上了,其实没有」最常见的形态。以后端返回的为准。
 */
export async function setBundle(
  base: string,
  key: string,
  value: string,
): Promise<Bundle | null> {
  try {
    const resp = await fetchT(base + '/api/config/bundles', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key, value }),
    }, WRITE_MS);
    if (!resp.ok) {
      console.error('[hud] 改档位被拒:', resp.status, await resp.text().catch(() => ''));
      return null;
    }
    const body = (await resp.json()) as { bundle?: unknown };
    return readBundle(body.bundle);
  } catch (err) {
    console.error('[hud] 改档位失败:', err);
    return null;
  }
}

/**
 * 这一档下一步该是什么值。布尔翻面;多态的那一档(自主)在浮层上也是一个推拉开关:
 * 开着(在最放手那一档)→ 退到次一档;关着(其余任何一档)→ 最放手那一档。三档的细调在「全部设置」。
 */
export function nextBundleValue(b: Bundle): string | null {
  if (b.unwired || !b.type) return null;
  if (b.type === 'boolean') return b.value === 'true' ? 'false' : 'true';
  const opts = b.options ?? [];
  if (opts.length > 0) {
    const top = opts[opts.length - 1] ?? null;
    return b.value === top ? (opts[opts.length - 2] ?? opts[0] ?? null) : top;
  }
  return null;
}


// ---------------------------------------------------------------------------
// 全部设置 —— 332 个键的细调面
// ---------------------------------------------------------------------------
//
// 分组**不在这里定义**:每个键属于哪一类由后端 `/api/config/all` 的 `category`
// 现算,面板只按 `settings_inventory.ts` 里那份**顺序提示**排一下。这条区分是
// 这个仓库栽过一次的地方 —— 从前分组写在前端一份手写清单里,漏一个键的后果是
// 「它在设置页上完全看不见,后端却明明有它,还不报错」。

export interface ConfigItem {
  readonly key: string;
  /** 当前值。后端给的是字符串,原样搬 —— 不预先按 type 转,转错了看不出来。 */
  readonly value: string;
  readonly defaultValue: string;
  /** boolean / select / number / string / url / password … 决定画什么控件 */
  readonly type: string;
  readonly category: string;
  readonly description: string;
  /** 中文名(后端 `core/routes/config_labels.py` 给的)。空 = 后端没登记,画键名本身。 */
  readonly label: string;
  readonly options?: readonly string[];
  /**
   * 名字下面那一句(后端 `hint_for` 给的:描述里与名字重复的开头已去掉,下拉键用中文重写)。
   * 缺省(旧后端)时画 `description`;空串 = 名字已经把话说完,不画这一行。
   */
  readonly hint?: string;
  /** 取值 → 中文名,只给下拉键;没列的取值原样画。 */
  readonly optionLabels?: Readonly<Record<string, string>>;
  /**
   * 这个键是某个整档按钮的**主键**(值是那一档的名字)。按钮已经管着它,
   * 设置页不再摆第二个开关 —— 同一件事只有一个地方能拨。
   */
  readonly bundle?: string;
  /** 当前值偏离了默认。**这是留痕**,不是装饰。 */
  readonly overridden: boolean;
  /**
   * 改了这个键要重启才生效 —— 值是原因(后端 `core/routes/config_restart.py` 给的)。
   * 没有这条提示时,面板显示「已保存」、实际却要等下次启动才起作用。
   */
  readonly restartRequired?: string;
}

function readConfigItem(key: string, raw: unknown): ConfigItem | null {
  if (!raw || typeof raw !== 'object') return null;
  const o = raw as Record<string, unknown>;
  const str = (k: string): string => (typeof o[k] === 'string' ? (o[k] as string) : String(o[k] ?? ''));
  const value = str('value');
  const defaultValue = str('default');
  const opts = Array.isArray(o['options'])
    ? (o['options'] as unknown[]).map((v) => String(v))
    : undefined;
  const ol = o['option_labels'];
  const optionLabels: Record<string, string> = {};
  if (ol && typeof ol === 'object' && !Array.isArray(ol)) {
    for (const [v, name] of Object.entries(ol as Record<string, unknown>)) {
      if (typeof name === 'string' && name) optionLabels[v] = name;
    }
  }
  return {
    key,
    value,
    defaultValue,
    type: str('type') || 'string',
    // 后端没给 category 时归到 other 而不是丢掉 —— 丢掉就等于那个键在设置页上
    // 消失了,而它在后端明明存在。
    category: str('category') || 'other',
    description: str('description'),
    label: str('label'),
    ...(typeof o['hint'] === 'string' ? { hint: o['hint'] as string } : {}),
    ...(opts && opts.length ? { options: opts } : {}),
    ...(Object.keys(optionLabels).length ? { optionLabels } : {}),
    ...(typeof o['bundle'] === 'string' && o['bundle'] ? { bundle: o['bundle'] as string } : {}),
    overridden: value !== defaultValue,
    ...(typeof o['restart_required'] === 'string' && o['restart_required']
      ? { restartRequired: o['restart_required'] as string }
      : {}),
  };
}

/** 拉全部配置。拉不到返回 null —— **不返回空对象**:「没接上」与「一个键都没有」是两件事。 */
export async function fetchAllConfig(base: string): Promise<readonly ConfigItem[] | null> {
  try {
    const resp = await fetchT(base + '/api/config/all', { headers: { Accept: 'application/json' } }, READ_MS);
    if (!resp.ok) {
      console.error('[hud] 拉配置失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    const out: ConfigItem[] = [];
    for (const [k, v] of Object.entries(body)) {
      const item = readConfigItem(k, v);
      if (item) out.push(item);
    }
    return out;
  } catch (err) {
    console.error('[hud] 拉配置失败:', err);
    return null;
  }
}

/**
 * 写回若干个键。返回后端**认下来**的那些键,失败返回 null。
 *
 * 后端那条路是「先落盘、成功才应用到内存」,而且批次里有一个未知键就整批 400。
 * 所以这里不做乐观更新:写成功之后重新拉一次,以后端为准。
 */
export async function saveConfig(
  base: string,
  changes: Readonly<Record<string, string>>,
): Promise<boolean> {
  try {
    const resp = await fetchT(base + '/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ config: changes }),
    }, WRITE_MS);
    if (!resp.ok) {
      console.error('[hud] 保存配置被拒:', resp.status, await resp.text().catch(() => ''));
      return false;
    }
    return true;
  } catch (err) {
    console.error('[hud] 保存配置失败:', err);
    return false;
  }
}


// ---------------------------------------------------------------------------
// 本机模型档位 —— A/B/C/D
// ---------------------------------------------------------------------------
//
// 档位表的唯一定义处是 core/model_catalog.py 的 _TIERS。面板只渲染
// `GET /api/v1/models/catalog` 返回的东西,一个字都不自己存 —— 目录里加一档、
// 改一个型号,面板要立刻跟着变,而不是等人回来改前端。

function readTier(raw: unknown, fitMap: Record<string, unknown>): ModelTier | null {
  if (!raw || typeof raw !== 'object') return null;
  const o = raw as Record<string, unknown>;
  const key = typeof o['key'] === 'string' ? o['key'] : '';
  if (!key) return null;

  const f = (fitMap[key] ?? {}) as Record<string, unknown>;
  const rawFit = typeof f['fit'] === 'string' ? f['fit'] : '';
  // 后端没给判断就是**没判断**。这里不补 'ok' —— 补了就是把「不知道」画成「能跑」。
  const fit: ModelTier['fit'] =
    rawFit === 'ok' || rawFit === 'no_gpu' || rawFit === 'insufficient_vram' ? rawFit : 'unknown';

  return {
    key,
    label: typeof o['label'] === 'string' ? o['label'] : key,
    desc: typeof o['desc'] === 'string' ? o['desc'] : '',
    kind: typeof o['kind'] === 'string' ? o['kind'] : '',
    activeTags: Array.isArray(o['active_tags'])
      ? (o['active_tags'] as unknown[]).filter((v): v is string => typeof v === 'string')
      : [],
    fit,
    fitReason: typeof f['reason'] === 'string' ? f['reason'] : fit === 'unknown' ? '硬件未探测到' : '',
    blockedBy: Array.isArray(f['blocked_by'])
      ? (f['blocked_by'] as unknown[]).filter((v): v is string => typeof v === 'string')
      : [],
  };
}

/** 拉一次档位目录。拉不到返回 null —— 与「一档都没有」是两件事。 */
export async function fetchTiers(base: string): Promise<TierView | null> {
  try {
    const resp = await fetchT(base + '/api/v1/models/catalog', {
      headers: { Accept: 'application/json' },
    }, READ_MS);
    if (!resp.ok) {
      console.error('[hud] 拉档位目录失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    if (!Array.isArray(body['tiers'])) return null;
    const fitMap = (body['tier_fit'] ?? {}) as Record<string, unknown>;
    const tiers = (body['tiers'] as unknown[])
      .map((t) => readTier(t, fitMap))
      .filter((t): t is ModelTier => t !== null);
    const current = typeof body['current_tier'] === 'string' ? body['current_tier'] : '';

    // 感知位/推理位从**当前那一档**的 slots 里取。取不到就是空数组 —— 岛内那行
    // 会说「未知」,而不是编一个型号名出来。
    const cur = (body['tiers'] as unknown[]).find(
      (t) => (t as Record<string, unknown>)?.['key'] === current,
    ) as Record<string, unknown> | undefined;
    const slots = Array.isArray(cur?.['slots'])
      ? (cur!['slots'] as unknown[])
          .map((s) => s as Record<string, unknown>)
          .map((s) => ({
            role: typeof s['role'] === 'string' ? s['role'] : '',
            model: typeof s['selected'] === 'string' ? s['selected'] : '',
          }))
          .filter((s) => s.role !== '')
      : [];

    return { current, tiers, slots };
  } catch (err) {
    console.error('[hud] 拉档位目录失败:', err);
    return null;
  }
}

/** 本体自己是谁、用的哪个容器运行时(``GET /api/v1/panel/self``)。空串 = 没有。 */
export interface PanelSelf {
  /** 正在答话的那个 Agent 的名字(后端实例的类名,比如 OpenClawd) */
  readonly agent: string;
  /** docker / podman;一个都没有就是空串 */
  readonly containerRuntime: string;
}

/** 拉一次。拉不到就是 null —— 左下那两行说「没问到」,而不是编一个名字出来。 */
export async function fetchPanelSelf(base: string): Promise<PanelSelf | null> {
  try {
    const resp = await fetchT(base + '/api/v1/panel/self', { headers: { Accept: 'application/json' } }, READ_MS);
    if (!resp.ok) {
      console.error('[hud] 拉本体信息失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    return {
      agent: typeof body['agent'] === 'string' ? body['agent'] : '',
      containerRuntime: typeof body['container_runtime'] === 'string' ? body['container_runtime'] : '',
    };
  } catch (err) {
    console.error('[hud] 拉本体信息失败:', err);
    return null;
  }
}

/**
 * 换档。**不在前端先乐观切一下** —— 换档要驱逐旧模型、拉新模型,失败的可能性
 * 比翻一个开关大得多;先切了再对账的话,界面会停在一个后端并不认同的档位上。
 *
 * 返回 ``runtime_gaps``:后端算出来的「这一档缺什么依赖」。**必须画出来** ——
 * 只写日志等于没说,用户会以为换成了而其实那一档跑不起来。
 */
export async function setTier(
  base: string,
  key: string,
): Promise<{ ok: boolean; gaps: readonly string[] }> {
  try {
    const resp = await fetchT(base + '/api/v1/models/tier', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tier: key }),
    }, NO_LIMIT);
    if (!resp.ok) {
      console.error('[hud] 换档被拒:', resp.status, await resp.text().catch(() => ''));
      return { ok: false, gaps: [] };
    }
    const body = (await resp.json()) as Record<string, unknown>;
    const gaps = Array.isArray(body['runtime_gaps'])
      ? (body['runtime_gaps'] as unknown[])
          .map((g) => (g as Record<string, unknown>)?.['detail'])
          .filter((d): d is string => typeof d === 'string')
      : [];
    return { ok: body['success'] === true, gaps };
  } catch (err) {
    console.error('[hud] 换档失败:', err);
    return { ok: false, gaps: [] };
  }
}


// ---------------------------------------------------------------------------
// 会话历史 —— 面板不该每次打开都从空白开始
// ---------------------------------------------------------------------------

/**
 * 把一条会话的历史读回来。**三种结果,三件事:**
 *
 *   * 数组      —— 读到了(可能是空的:这条会话确实没说过话)
 *   * null      —— 后端**说**它不认识这条会话(404 / success:false),通常是本地记的 id 过期了
 *   * undefined —— **没问到**:后端没起来、连接断了、超时、5xx
 *
 * 后两种以前都是 null,于是一次「面板比后端先起来」的启动就被当成「会话过期」—— 调用方当场
 * 把本地记的会话 id 删了,对话就这样被忘掉了。没问到不是答案,不能据此丢东西。
 */
export async function fetchHistory(
  base: string,
  sessionId: string,
  maxTurns = 50,
): Promise<readonly Turn[] | null | undefined> {
  if (!sessionId) return null;
  try {
    const resp = await fetchT(
      `${base}/api/v1/sessions/${encodeURIComponent(sessionId)}/history?max_turns=${maxTurns}`,
      { headers: { Accept: 'application/json' } },
      READ_MS,
    );
    if (!resp.ok) {
      // 404 = 后端不认识这条会话(通常是本地存的 id 过期了)。这不是错误,
      // 但也不是「没有历史」—— 交给调用方决定要不要重开一条。
      // 别的状态码(5xx、网关还在起)是**没问到**,不是答案。
      console.error('[hud] 拉历史失败:', resp.status);
      return resp.status === 404 ? null : undefined;
    }
    const body = (await resp.json()) as { success?: boolean; history?: unknown };
    if (body.success === false || !Array.isArray(body.history)) return null;
    return body.history
      .map((raw, i) => readHistoryTurn(raw, i))
      .filter((t): t is Turn => t !== null);
  } catch (err) {
    console.error('[hud] 拉历史失败:', err);
    return undefined;
  }
}

function readHistoryTurn(raw: unknown, i: number): Turn | null {
  if (!raw || typeof raw !== 'object') return null;
  const o = raw as Record<string, unknown>;
  const text = typeof o['content'] === 'string' ? o['content'] : '';
  if (!text) return null;
  // 后端的角色是 user / assistant / system。system 不上屏 —— 它是给模型的,
  // 不是说给人听的;画出来会让人以为自己看漏了一段对话。
  const role = String(o['role'] ?? '');
  if (role === 'system') return null;
  const md = (o['metadata'] ?? {}) as Record<string, unknown>;
  const files = Array.isArray(md['ingested_files']) ? (md['ingested_files'] as unknown[]) : [];
  const pictures = typeof md['pictures'] === 'number' ? md['pictures'] : 0;
  return {
    id: `h-${i}-${String(o['timestamp'] ?? '')}`,
    role: role === 'user' ? 'user' : 'agent',
    text,
    pending: '',
    attachments: [
      ...files
        .filter((f): f is string => typeof f === 'string')
        .map((name) => ({ kind: 'file' as const, name, note: '' })),
      ...(pictures ? [{ kind: 'image' as const, name: `${pictures} 张图`, note: '' }] : []),
    ],
    // 历史里的每一条都已经说完了 —— streaming 为真会让最后一条永远转圈。
    streaming: false,
  };
}


// ---------------------------------------------------------------------------
// 喂东西进去 —— 选中的文件要真的进对话与记忆
// ---------------------------------------------------------------------------

/**
 * 把用户挑的文件补录成对话轮次。
 *
 * `/api/v1/sessions/ingest_turns` 走的是 `record_session_turn` 那道统一记忆门
 * (会话历史 + 工作记忆 + 对话记忆 + 统一语义记忆一次写齐)。所以喂进去的东西
 * **和正常说话走的是同一条路** —— 不是另存一份面板自己的清单。
 *
 * 返回后端实际录进去了几条。`null` = 没接上。**「录了 0 条」和「没接上」要分开**:
 * 前者是文件被后端拒了(空内容、格式不认),后者是请求根本没到。
 */
export async function ingestFiles(
  base: string,
  sessionId: string,
  files: readonly { readonly name: string; readonly text: string }[],
): Promise<number | null> {
  if (!sessionId || !files.length) return null;
  try {
    const resp = await fetchT(base + '/api/v1/sessions/ingest_turns', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session_id: sessionId,
        turns: files.map((f) => ({
          role: 'user',
          content: f.text,
          ts: Date.now() / 1000,
          // 留痕:这条轮次是喂进来的文件,不是人打出来的。历史读回来时靠它
          // 还原成附件,而不是一整屏莫名其妙的正文。
          metadata: { source: 'panel_ingest', ingested_files: [f.name] },
        })),
      }),
    }, NO_LIMIT);
    if (!resp.ok) {
      console.error('[hud] 喂文件被拒:', resp.status, await resp.text().catch(() => ''));
      return null;
    }
    const body = (await resp.json()) as { success?: boolean; ingested?: unknown };
    if (body.success !== true) return null;
    return typeof body.ingested === 'number' ? body.ingested : 0;
  } catch (err) {
    console.error('[hud] 喂文件失败:', err);
    return null;
  }
}


// ---------------------------------------------------------------------------
// 隐私暂停 —— 一按就别看了
// ---------------------------------------------------------------------------

/**
 * 暂停 / 恢复桌面感知。返回**写成功了没有**,不返回状态。
 *
 * 闸门在后端的 DesktopPerceptionStore(唯一进出口),一按四个消费方同时失明,
 * 没有绕行路径。
 *
 * **这里不把新状态带回去。** 停没停的唯一权威是 posture 帧里的
 * `perception.privacy_paused`,每一帧都带着;写完等下一帧即可(最快 0.4 秒)。
 * 从这条路再回传一份,就是同一个事实两处各存 —— 别处按停之后两份会立刻打架。
 *
 * 曾经这里有一个 `fetchPrivacy()` 启动时问一次 HTTP。它和帧里那份是同一件事,
 * 而且只在启动那一刻对;删了。
 */
export async function setPrivacy(base: string, paused: boolean): Promise<boolean> {
  // **整条路径写全,不要拼。** 拼出来的路径在源码里只是两截字符串,
  // tests/test_api_surface_contract.py 那道「面板调的端点后端必须有」的门
  // 扫不出完整地址 —— 它会把前缀 `/api/perception/desktop` 当成一个端点,报成
  // 「后端没有这个端点」。门看不见的调用,等于这条路没有人守。
  const path = paused
    ? '/api/perception/desktop/privacy/pause'
    : '/api/perception/desktop/privacy/resume';
  try {
    const resp = await fetchT(base + path + '?reason=panel', { method: 'POST' }, WRITE_MS);
    if (!resp.ok) {
      console.error('[hud] 切隐私状态被拒:', resp.status);
      return false;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    if (body['success'] !== true) return false;
    // 后端回了 200 却没说自己现在停没停 —— 那不算写成功。**不当作成功**:
    // 界面会因此不提示任何东西,而人以为按下去了。
    const st = (body['privacy'] ?? {}) as Record<string, unknown>;
    return typeof st['paused'] === 'boolean';
  } catch (err) {
    console.error('[hud] 切隐私状态失败:', err);
    return false;
  }
}


// ---------------------------------------------------------------------------
// 记忆卡片 —— 一条线折成的三天切片
// ---------------------------------------------------------------------------
//
// **「怎么切」不在这里。** 三天这个粒度、边界锚在哪、weight 相对谁归一,全部在
// 后端 core/memory_cards.py 一处。面板照着切好的片画,自己不做任何分段判断 ——
// 否则同一条线在这里切五张、在别的界面切六张,两边都以为自己是对的。

/** 后端给的「结果不明的操作」→ 只取给人看的那一句。认不出的条目丢掉,不猜。 */
function readActionSummaries(raw: unknown): readonly string[] {
  if (!Array.isArray(raw)) return [];
  return raw
    .map((r) => (r && typeof r === 'object' ? (r as Record<string, unknown>)['summary'] : null))
    .filter((s): s is string => typeof s === 'string' && s.length > 0);
}

/**
 * 最近「结果不明」的操作:被叫停时正在飞的、上次进程中断时没记上结果的。
 *
 * ``null`` = 没问到(后端没接上);``[]`` = 问到了,没有。两者不能混 —— 前者不该提示任何东西,
 * 后者才是「放心」。
 */
export async function fetchUnresolvedActions(base: string): Promise<readonly string[] | null> {
  try {
    const resp = await fetchT(`${base}/api/v1/presence/unresolved-actions`, {
      headers: { Accept: 'application/json' },
    }, READ_MS);
    if (!resp.ok) return null;
    const body = (await resp.json()) as Record<string, unknown>;
    if (body['success'] !== true) return null;
    return readActionSummaries(body['actions']);
  } catch (err) {
    console.error('[hud] 问结果不明的操作失败:', err);
    return null;
  }
}

/** 后台自发委托没做完的一件事（超时 / 失败）。 */
export interface AmbientIncident {
  readonly task: string;
  readonly explanation: string;
  readonly tLast: number;
}

/**
 * 只认「后台委托没做完」这两类 —— 那是循环自己悄悄派的活，人未必知道它曾经在做。
 * 额度用完、决策脑慢了这类是正常的治理，不值得打扰人（降级当下已经写在决策的理由里）。
 * 认不出的条目丢掉，不猜。
 */
function readAmbientIncidents(raw: unknown): readonly AmbientIncident[] {
  if (!Array.isArray(raw)) return [];
  const out: AmbientIncident[] = [];
  for (const r of raw) {
    if (!r || typeof r !== 'object') continue;
    const o = r as Record<string, unknown>;
    if (o['kind'] !== 'delegate_timeout' && o['kind'] !== 'delegate_failed') continue;
    if (typeof o['explanation'] !== 'string' || typeof o['t_last'] !== 'number') continue;
    out.push({
      task: typeof o['task'] === 'string' ? o['task'] : '',
      explanation: o['explanation'],
      tLast: o['t_last'],
    });
  }
  return out;
}

/**
 * ``since`` 之后还在发生的、没做完的后台委托。新的在前。
 *
 * ``null`` = 没问到(后端没接上);``[]`` = 问到了,没有。两者不能混 —— 前者不该提示任何东西。
 */
export async function fetchAmbientIncidents(
  base: string,
  since: number,
): Promise<readonly AmbientIncident[] | null> {
  try {
    const resp = await fetchT(
      `${base}/api/v1/presence/ambient-status?since=${encodeURIComponent(String(since))}`,
      { headers: { Accept: 'application/json' } },
      READ_MS,
    );
    if (!resp.ok) return null;
    const body = (await resp.json()) as Record<string, unknown>;
    if (body['success'] !== true) return null;
    return readAmbientIncidents(body['incidents']);
  } catch (err) {
    console.error('[hud] 问后台委托的留痕失败:', err);
    return null;
  }
}

/**
 * 让它现在住手:取消在跑的请求、掐断在念的话、打断双工里正在说的那一句。
 *
 * 不是断开 SSE:断开只能停面板**自己**发起的那一轮,而它可能正因为一句语音在动你的
 * 鼠标键盘。后端把它停下之后,这一轮的 SSE 会照常收尾,done 帧带 `stopped: true`。
 *
 * 返回后端有没有接下这次「停」。没接下时调用方自己断开 SSE 兜底。
 */
export async function stopActivity(base: string, reason: string): Promise<boolean> {
  try {
    const resp = await fetchT(
      `${base}/api/v1/presence/stop?reason=${encodeURIComponent(reason)}`,
      { method: 'POST' },
      WRITE_MS,
    );
    if (!resp.ok) {
      console.error('[hud] 停止被拒:', resp.status);
      return false;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    return body['success'] === true;
  } catch (err) {
    console.error('[hud] 停止失败:', err);
    return false;
  }
}

/**
 * 当前对话主线是哪一条会话。
 *
 * 面板只是这份上下文的一个视图:语音、双工、它自己开口说的话都记在这一条上
 * (判据在后端 core/conversation_mainline.py,这里不另判)。所以打开面板时先问它,
 * 而不是只认本地记着的那一条 —— 面板关着的时候说过的话,全在主线上。
 *
 * `''` = 还没有任何真实对话;`null` = 没问到(后端没接上)。两者不能混:
 * 前者就该从空白开始,后者该退回本地记着的那一条。
 */
export async function fetchPrimarySession(base: string): Promise<string | null> {
  try {
    const resp = await fetchT(`${base}/api/v1/sessions/primary`, {
      headers: { Accept: 'application/json' },
    }, READ_MS);
    if (!resp.ok) return null;
    const body = (await resp.json()) as Record<string, unknown>;
    if (body['success'] !== true) return null;
    return typeof body['session_id'] === 'string' ? body['session_id'] : null;
  } catch (err) {
    console.error('[hud] 问对话主线失败:', err);
    return null;
  }
}

function readCard(raw: unknown): MemoryCard | null {
  if (!raw || typeof raw !== 'object') return null;
  const o = raw as Record<string, unknown>;
  const id = typeof o['id'] === 'string' ? o['id'] : '';
  if (!id) return null;
  return {
    id,
    title: typeof o['title'] === 'string' ? o['title'] : '',
    from: typeof o['from'] === 'string' ? o['from'] : '',
    to: typeof o['to'] === 'string' ? o['to'] : '',
    // **null 不能塌成 0。** 0 = 这三天确实什么都没发生;null = 这三天没有留下
    // 可读的记录。卡面上前者是空、后者是虚线空心,人看到的下一步完全不同。
    weight: typeof o['weight'] === 'number' ? o['weight'] : null,
    turns: typeof o['turns'] === 'number' ? o['turns'] : 0,
    modalities: Array.isArray(o['modalities'])
      ? (o['modalities'] as unknown[]).filter((m): m is string => typeof m === 'string')
      : [],
    profile: Array.isArray(o['profile'])
      ? (o['profile'] as unknown[]).filter((n): n is number => typeof n === 'number')
      : [],
  };
}

/** 拉这条线的卡片。null = 没接上或后端不认识这条会话,与「一张卡都没有」不同。 */
export async function fetchCards(
  base: string,
  sessionId: string,
): Promise<readonly MemoryCard[] | null> {
  if (!sessionId) return null;
  try {
    const resp = await fetchT(
      base + '/api/v1/memory/cards?session_id=' + encodeURIComponent(sessionId),
      { headers: { Accept: 'application/json' } },
      READ_MS,
    );
    if (!resp.ok) {
      console.error('[hud] 拉记忆卡片失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as { known?: boolean; cards?: unknown };
    // 后端不认识这条会话时 known=false。**那不是「没有卡片」** —— 返回空数组
    // 会让面板画出一个干净的空态,人以为自己真的没聊过。
    if (body.known !== true || !Array.isArray(body.cards)) return null;
    return body.cards.map(readCard).filter((c): c is MemoryCard => c !== null);
  } catch (err) {
    console.error('[hud] 拉记忆卡片失败:', err);
    return null;
  }
}


/**
 * 抽出来那张卡那几天说了什么。
 *
 * **区间判断不在这里。** 面板拿到卡片之后自己按 from/to 去筛历史,等于在前端
 * 重做一遍切片 —— 两处对「这一天算前一张还是后一张」的理解迟早不一致,而不
 * 一致的表现是「点开这张卡少了两句」,没人会去查。所以问后端要,后端用与卡片
 * 列表**同一套分桶**取出来。
 *
 * `null` = 没接上。`found: false` = 这张卡后端不认识(面板手上那张过期了)——
 * 与「这几天确实没说话」是两件事,后者是 `found: true` 加一个空数组。
 */
export async function fetchCardTurns(
  base: string,
  sessionId: string,
  cardId: string,
): Promise<{ turns: readonly Turn[]; total: number; truncated: boolean } | null> {
  if (!sessionId || !cardId) return null;
  try {
    const resp = await fetchT(
      `${base}/api/v1/memory/cards/${encodeURIComponent(cardId)}/turns` +
        `?session_id=${encodeURIComponent(sessionId)}`,
      { headers: { Accept: 'application/json' } },
      READ_MS,
    );
    if (!resp.ok) {
      console.error('[hud] 拉卡片内容失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    if (body['found'] !== true || !Array.isArray(body['turns'])) return null;
    return {
      turns: (body['turns'] as unknown[])
        .map((raw, i) => readHistoryTurn(raw, i))
        .filter((t): t is Turn => t !== null),
      total: typeof body['total'] === 'number' ? body['total'] : 0,
      truncated: body['truncated'] === true,
    };
  } catch (err) {
    console.error('[hud] 拉卡片内容失败:', err);
    return null;
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// 我的模型服务 —— 用户自己声明的端点
//
// 与上面那些「配置项」不同:这是一张**对象表**,不是扁平的键值。所以它不走
// /api/config,自己一条路。后端判据全在 core/user_providers.py,这里只搬运。
// ─────────────────────────────────────────────────────────────────────────────

/** 一条用户声明的端点。**没有 api_key 字段** —— 后端永不回显密钥,只给 has_key。 */
export interface UserProvider {
  readonly id: string;
  readonly label: string;
  readonly base_url: string;
  readonly protocol: string;
  /** 当前认哪些型号(网关报的优先,其次是人手填的)。 */
  readonly models: readonly string[];
  /** 人手填的那份。空 = 交给网关的 /models 去发现。 */
  readonly declared_models: readonly string[];
  /** 网关自己报的那份。空 = **没问出来**,不是「网关是空的」。 */
  readonly discovered_models: readonly string[];
  /** live=两步都过 · declared=网关不报型号但人手填了且试调过 · unverified=没过 */
  readonly state: string;
  /** 没过的时候卡在哪一步。过了就是空串。 */
  readonly state_reason: string;
  readonly verified_at: number | null;
  readonly added_by: string;
  readonly has_key: boolean;
}

function readUserProvider(v: unknown): UserProvider | null {
  if (!v || typeof v !== 'object') return null;
  const o = v as Record<string, unknown>;
  if (typeof o['id'] !== 'string') return null;
  const strs = (k: string): string[] =>
    Array.isArray(o[k]) ? (o[k] as unknown[]).filter((x): x is string => typeof x === 'string') : [];
  return {
    id: o['id'],
    label: typeof o['label'] === 'string' ? o['label'] : o['id'],
    base_url: typeof o['base_url'] === 'string' ? o['base_url'] : '',
    protocol: typeof o['protocol'] === 'string' ? o['protocol'] : 'openai',
    models: strs('models'),
    declared_models: strs('declared_models'),
    discovered_models: strs('discovered_models'),
    state: typeof o['state'] === 'string' ? o['state'] : 'unverified',
    state_reason: typeof o['state_reason'] === 'string' ? o['state_reason'] : '',
    verified_at: typeof o['verified_at'] === 'number' ? o['verified_at'] : null,
    added_by: typeof o['added_by'] === 'string' ? o['added_by'] : 'user',
    has_key: o['has_key'] === true,
  };
}

/** 端点清单 + 后端支持哪些协议。 */
export interface UserProviderPage {
  readonly providers: readonly UserProvider[];
  /**
   * 后端认哪些协议。**由后端给,前端不自己写死** —— 写死就成了第二处权威:
   * 后端加一种,界面永远看不见;后端去掉一种,界面还让人选,选了才 400。
   */
  readonly supportedProtocols: readonly string[];
}

/** 拉这台机器上声明过的端点。拉不到返回 null —— 与「一条都没有」是两件事。 */
export async function fetchUserProviders(base: string): Promise<UserProviderPage | null> {
  try {
    const resp = await fetchT(base + '/api/v1/providers/user', {
      headers: { Accept: 'application/json' },
    }, READ_MS);
    if (!resp.ok) {
      console.error('[hud] 拉用户端点失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    const rows = Array.isArray(body['providers']) ? (body['providers'] as unknown[]) : [];
    const protos = Array.isArray(body['supported_protocols'])
      ? (body['supported_protocols'] as unknown[]).filter((x): x is string => typeof x === 'string')
      : [];
    return {
      providers: rows.map(readUserProvider).filter((x): x is UserProvider => x !== null),
      supportedProtocols: protos,
    };
  } catch (err) {
    console.error('[hud] 拉用户端点失败:', err);
    return null;
  }
}

/** 新增或改一条。后端拒绝时返回它给的那句人话 —— 直接显示给用户,别自己编。 */
export async function saveUserProvider(
  base: string,
  body: {
    id: string;
    label: string;
    base_url: string;
    protocol: string;
    models: readonly string[];
    api_key?: string;
  },
): Promise<{ ok: true; row: UserProvider } | { ok: false; reason: string }> {
  try {
    const resp = await fetchT(base + '/api/v1/providers/user', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }, WRITE_MS);
    const json = (await resp.json()) as Record<string, unknown>;
    if (!resp.ok) {
      const detail = typeof json['detail'] === 'string' ? json['detail'] : `后端拒绝了（HTTP ${resp.status}）`;
      return { ok: false, reason: detail };
    }
    const row = readUserProvider(json);
    return row ? { ok: true, row } : { ok: false, reason: '后端返回的内容看不懂' };
  } catch (err) {
    return { ok: false, reason: `发不出去：${String(err)}` };
  }
}

/**
 * 两步自证。**没通过也返回 ok** —— 「没通过」是一个结论,不是一次请求错误,
 * 结论在 row.state / row.state_reason 里。
 */
export async function verifyUserProvider(
  base: string,
  id: string,
): Promise<UserProvider | null> {
  try {
    const resp = await fetchT(base + '/api/v1/providers/user/' + encodeURIComponent(id) + '/verify', {
      method: 'POST',
      headers: { Accept: 'application/json' },
    }, WRITE_MS);
    if (!resp.ok) return null;
    return readUserProvider(await resp.json());
  } catch (err) {
    console.error('[hud] 验证端点失败:', err);
    return null;
  }
}

/** 删掉一条（连同它在 vault 里的密钥）。 */
export async function deleteUserProvider(base: string, id: string): Promise<boolean> {
  try {
    const resp = await fetchT(base + '/api/v1/providers/user/' + encodeURIComponent(id), {
      method: 'DELETE',
    }, WRITE_MS);
    return resp.ok;
  } catch (err) {
    console.error('[hud] 删除端点失败:', err);
    return false;
  }
}

// ── 模型服务商目录 ─────────────────────────────────────────────────────────────
//
// 每家厂商一张卡:填 Key、配没配、通没通、有哪些型号、参与哪些任务的选路。
// 事实全在后端 core/provider_catalog.py(读 PROVIDER_REGISTRY 与偏好表),这里只搬运。
// **没有「密钥值」这个字段** —— 后端只给「这个 Key 名配没配」。写 Key 走 saveConfig
// (POST /api/config,落 runtime/secrets.env),验证走 /api/v1/models/verify-provider。

export interface VendorUrl {
  /** 这个地址对应的配置键,例如 OPENAI_API_BASE */
  readonly env: string;
  /** 当前生效的值(地址不是密钥,明文给)。空 = 用 default */
  readonly value: string;
  readonly default: string;
}

export interface Vendor {
  readonly id: string;
  readonly label: string;
  readonly group: string;
  readonly note: string;
  /** registry = 路由器里的直连厂商;extra = 聚合 / 自建 / 识屏这类「也要填一个东西」的入口 */
  readonly kind: string;
  /** 这家认哪几个 Key 名(第一个是规范名,其余是别名) */
  readonly keyEnvs: readonly string[];
  /** 每个 Key 名各自配没配 */
  readonly keyState: Readonly<Record<string, boolean>>;
  readonly configured: boolean;
  readonly urlEnvs: readonly VendorUrl[];
  readonly defaultModel: string;
  readonly models: readonly string[];
  readonly realtimeModels: readonly string[];
  /** 有资格参与哪些任务类型的选路(后端偏好表) */
  readonly roles: readonly string[];
  /** true = 不自动参与选路(有意如此,如智谱编码套餐),不是漏配 */
  readonly optIn: boolean;
  /** 路由器里有没有这家;null = 不是路由厂商/没问到 —— 与 false 是两件事 */
  readonly registered: boolean | null;
  readonly available: boolean | null;
}

export interface VendorPage {
  readonly groups: readonly { readonly id: string; readonly label: string }[];
  readonly vendors: readonly Vendor[];
  /** 卡片已认领的配置键:细调页据此不再重复列一遍 */
  readonly ownedKeys: readonly string[];
}

function readVendor(v: unknown): Vendor | null {
  if (!v || typeof v !== 'object') return null;
  const o = v as Record<string, unknown>;
  if (typeof o['id'] !== 'string') return null;
  const strs = (k: string): string[] =>
    Array.isArray(o[k]) ? (o[k] as unknown[]).filter((x): x is string => typeof x === 'string') : [];
  const str = (k: string): string => (typeof o[k] === 'string' ? (o[k] as string) : '');
  const state: Record<string, boolean> = {};
  const rawState = o['key_state'];
  if (rawState && typeof rawState === 'object') {
    for (const [k, val] of Object.entries(rawState as Record<string, unknown>)) state[k] = val === true;
  }
  const urls: VendorUrl[] = [];
  if (Array.isArray(o['url_envs'])) {
    for (const u of o['url_envs'] as unknown[]) {
      if (u && typeof u === 'object' && typeof (u as Record<string, unknown>)['env'] === 'string') {
        const r = u as Record<string, unknown>;
        urls.push({
          env: r['env'] as string,
          value: typeof r['value'] === 'string' ? r['value'] : '',
          default: typeof r['default'] === 'string' ? r['default'] : '',
        });
      }
    }
  }
  const live = (o['live'] && typeof o['live'] === 'object' ? o['live'] : {}) as Record<string, unknown>;
  const tri = (x: unknown): boolean | null => (typeof x === 'boolean' ? x : null);
  return {
    id: o['id'],
    label: str('label') || o['id'],
    group: str('group'),
    note: str('note'),
    kind: str('kind'),
    keyEnvs: strs('key_envs'),
    keyState: state,
    configured: o['configured'] === true,
    urlEnvs: urls,
    defaultModel: str('default_model'),
    models: strs('models'),
    realtimeModels: strs('realtime_models'),
    roles: strs('roles'),
    optIn: o['opt_in'] === true,
    registered: tri(live['registered']),
    available: tri(live['available']),
  };
}

/** 拉厂商目录。拉不到返回 null —— 与「一家都没有」是两件事。 */
export async function fetchVendors(base: string): Promise<VendorPage | null> {
  try {
    const resp = await fetchT(base + '/api/v1/models/providers', { headers: { Accept: 'application/json' } }, READ_MS);
    if (!resp.ok) {
      console.error('[hud] 拉厂商目录失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    const rows = Array.isArray(body['vendors']) ? (body['vendors'] as unknown[]) : [];
    const groups = Array.isArray(body['groups']) ? (body['groups'] as unknown[]) : [];
    return {
      groups: groups
        .filter((g): g is Record<string, unknown> => !!g && typeof g === 'object')
        .map((g) => ({ id: String(g['id'] ?? ''), label: String(g['label'] ?? '') }))
        .filter((g) => g.id !== ''),
      vendors: rows.map(readVendor).filter((x): x is Vendor => x !== null),
      ownedKeys: Array.isArray(body['owned_keys'])
        ? (body['owned_keys'] as unknown[]).filter((x): x is string => typeof x === 'string')
        : [],
    };
  } catch (err) {
    console.error('[hud] 拉厂商目录失败:', err);
    return null;
  }
}

/** 一次真实试调的结论。ok=false 时 text 是后端给的那句人话(已脱敏)。 */
export interface VendorCheck {
  readonly ok: boolean;
  readonly text: string;
}

/**
 * 真发一次 1 token 的试调。**没通过也是一个结论,不是请求错误** —— 结论在返回值里;
 * 只有后端根本没接上才返回 null。
 */
export async function verifyVendor(base: string, id: string): Promise<VendorCheck | null> {
  const ctl = new AbortController();
  // 后端自己最多等路由刷新 8s + 试调 15s;给 30s,超了就说超了,别让按钮转一辈子。
  const timer = setTimeout(() => ctl.abort(), 30000);
  try {
    const resp = await fetchT(base + '/api/v1/models/verify-provider', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider: id }),
      signal: ctl.signal,
    }, WRITE_MS);
    if (!resp.ok) return null;
    const o = (await resp.json()) as Record<string, unknown>;
    if (o['ok'] === true) {
      const ms = typeof o['latency_ms'] === 'number' ? ` · ${Math.round(o['latency_ms'])} ms` : '';
      const model = typeof o['model'] === 'string' && o['model'] ? ` · ${o['model']}` : '';
      return { ok: true, text: `通了${model}${ms}` };
    }
    return { ok: false, text: typeof o['error'] === 'string' ? o['error'] : '没通(后端没说原因)' };
  } catch (err) {
    console.error('[hud] 验证厂商失败:', err);
    return { ok: false, text: '验证超时或没连上后端' };
  } finally {
    clearTimeout(timer);
  }
}

// ── 没收口的结果(真相链隔离队列) ─────────────────────────────────────────────
//
// 后端:core/truth_chain_recovery.py + core/routes/result_recovery.py。设备交回的结果要走
// 四步才算「写进了任务的真相」;没走完时后端已在后台**自动补跑过一次**(只补失败的那几步),
// 这里列的是补跑之后仍没收口的。回答当时已经交给用户了,这一段管的是「账对不上」的那部分。
// 原始结果内容不经接口外露,这里只有类型化字段。
//
// 不止设备交回的结果(`kind="task_result"`):Computer Use「说做完了、对着屏幕独立核对没通过」的
// 也在这里(`kind="computer_use"`,core/computer_use_verdict.py)—— 它的「再试一次」在后台把没做完的
// 部分再做一次,接口先回 `retrying`,做完这一条会更新。

export interface IsolatedResult {
  readonly key: string;
  /** `task_result`(设备交回的结果没写回任务记录)/ `computer_use`(桌面操作说做完了、核对没通过) */
  readonly kind: string;
  readonly taskId: string;
  readonly resultStatus: string;
  readonly deviceId: string;
  /** 哪几步没走通:truth_ingress / reconcile / authority_update / completion_linkage */
  readonly failedSteps: readonly string[];
  readonly reason: string;
  /** 第一次没收口时的原因(之后每试一次 `reason` 会换成最新那次的) */
  readonly firstReason: string;
  /** 一共试了几次(第一次 + 后台补跑 + 人工重试) */
  readonly attempts: number;
  readonly settledAt: string;
  /** 后端留没留原始消息。没留(太大)就**不能**再试 —— 按钮不画,别让人点一个注定失败的东西 */
  readonly retryable: boolean;
  readonly dismissed: boolean;
  /** 人点过「再试一次」、后台还在做 —— 这时不再画「再试一次」 */
  readonly retrying: boolean;
}

export interface IsolatedPage {
  readonly items: readonly IsolatedResult[];
  /** 还排着队、没到补跑时间的条数 */
  readonly pendingRetry: number;
}

function readIsolatedResult(raw: unknown): IsolatedResult | null {
  if (!raw || typeof raw !== 'object') return null;
  const o = raw as Record<string, unknown>;
  const key = typeof o['key'] === 'string' ? o['key'] : '';
  if (!key) return null;
  const steps = Array.isArray(o['failed_steps'])
    ? (o['failed_steps'] as unknown[]).filter((x): x is string => typeof x === 'string')
    : [];
  return {
    key,
    kind: typeof o['kind'] === 'string' && o['kind'] ? o['kind'] : 'task_result',
    taskId: typeof o['task_id'] === 'string' ? o['task_id'] : '',
    resultStatus: typeof o['result_status'] === 'string' ? o['result_status'] : '',
    deviceId: typeof o['device_id'] === 'string' ? o['device_id'] : '',
    failedSteps: steps,
    reason: typeof o['incomplete_reason'] === 'string' ? o['incomplete_reason'] : '',
    firstReason: typeof o['first_incomplete_reason'] === 'string' ? o['first_incomplete_reason'] : '',
    attempts: typeof o['attempts'] === 'number' ? o['attempts'] : 0,
    settledAt: typeof o['settled_at'] === 'string' ? o['settled_at'] : '',
    retryable: o['message_retained'] === true,
    dismissed: o['state'] === 'dismissed',
    retrying: o['retrying'] === true || o['state'] === 'retrying',
  };
}

/** 拉隔离队列(不含已知悉的)。拉不到返回 null —— 与「一条都没有」是两件事。 */
export async function fetchIsolatedResults(base: string): Promise<IsolatedPage | null> {
  try {
    const resp = await fetchT(base + '/api/v1/results/isolated', { headers: { Accept: 'application/json' } }, READ_MS);
    if (!resp.ok) {
      console.error('[hud] 拉隔离队列失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    const rows = Array.isArray(body['items']) ? (body['items'] as unknown[]) : [];
    const summary = (body['summary'] ?? {}) as Record<string, unknown>;
    return {
      items: rows.map(readIsolatedResult).filter((x): x is IsolatedResult => x !== null),
      pendingRetry: typeof summary['pending_retry'] === 'number' ? summary['pending_retry'] : 0,
    };
  } catch (err) {
    console.error('[hud] 拉隔离队列失败:', err);
    return null;
  }
}

/**
 * 再试一次(后端同样只重跑失败的步骤)。返回后端给的**结论**:
 * `recovered` = 这回收口了;`isolated` = 还是不行;`retrying` = 后台在做(Computer Use 那类,
 * 要几十秒,接口不让人干等);null = 请求本身没成。
 */
export async function retryIsolatedResult(
  base: string,
  key: string,
): Promise<'recovered' | 'isolated' | 'retrying' | null> {
  try {
    const resp = await fetchT(base + '/api/v1/results/isolated/' + encodeURIComponent(key) + '/retry', {
      method: 'POST',
      headers: { Accept: 'application/json' },
    }, NO_LIMIT);
    if (!resp.ok) return null;
    const body = (await resp.json()) as Record<string, unknown>;
    if (body['state'] === 'recovered') return 'recovered';
    return body['state'] === 'retrying' ? 'retrying' : 'isolated';
  } catch (err) {
    console.error('[hud] 重试隔离项失败:', err);
    return null;
  }
}

/**
 * 知悉 / 认可:两种结案,记录都保留(审计用)。
 * `dismiss` = 知道了,判它没做成;`accept` = 人看过、认它确实做完了。运维的「驳回 / 确认」落的是同一处。
 */
export async function closeIsolatedResult(base: string, key: string, how: 'dismiss' | 'accept'): Promise<boolean> {
  try {
    const resp = await fetchT(base + '/api/v1/results/isolated/' + encodeURIComponent(key) + '/' + how, {
      method: 'POST',
    }, WRITE_MS);
    return resp.ok;
  } catch (err) {
    console.error('[hud] 标记隔离项失败:', err);
    return false;
  }
}

// ── 等你批准的操作 ────────────────────────────────────────────────────────────
//
// 后端:core/approval_gate.py(唯一的「问人批准」入口)+ core/routes/approvals.py。
// 电脑这边发起、要人点头的操作在这里批:点了才执行,不点就不执行。WS 的 `approvals` 帧只是「清单变了」,
// 令牌在这里经带鉴权的 GET 取 —— 不走那条不带鉴权的 WS。

export interface PendingApproval {
  readonly requestId: string;
  readonly token: string;
  /** 一句人话:做什么(「打开 客厅灯」/ 工具名) */
  readonly what: string;
  /** 对哪个东西(设备号、路径……);空 = 说不出来 */
  readonly target: string;
  readonly risk: string;
  /** 有人(智能体那一轮)正等着这一条;false = 排着队,批了之后调用方重试 */
  readonly waiting: boolean;
  readonly requestedAt: number;
  /** 还剩几秒就不等了(只有 waiting 的才有) */
  readonly waitS: number | null;
  /** 只能批这一次、下回还得问(新设备接入) —— 那就只给两个按钮 */
  readonly onceOnly: boolean;
  /** 答应的那个按钮上写什么;空 = 「批准」 */
  readonly verb: string;
}

export type ApprovalScope = 'session' | 'once' | 'always';

function readApproval(raw: unknown): PendingApproval | null {
  if (!raw || typeof raw !== 'object') return null;
  const o = raw as Record<string, unknown>;
  const id = typeof o['request_id'] === 'string' ? o['request_id'] : '';
  const token = typeof o['ack_token'] === 'string' ? o['ack_token'] : '';
  if (!id || !token) return null;
  const ctx = (o['context'] ?? {}) as Record<string, unknown>;
  const at = typeof o['requested_at'] === 'string' ? Date.parse(o['requested_at']) / 1000 : 0;
  return {
    requestId: id,
    token,
    what: typeof ctx['what'] === 'string' && ctx['what'] ? ctx['what'] : String(o['action'] ?? ''),
    target: typeof ctx['target'] === 'string' ? ctx['target'] : '',
    risk: typeof o['risk_level'] === 'string' ? o['risk_level'] : '',
    waiting: ctx['waited'] === true,
    requestedAt: Number.isFinite(at) ? at : 0,
    waitS: typeof ctx['wait_s'] === 'number' ? ctx['wait_s'] : null,
    onceOnly: Array.isArray(ctx['grant_choices']) && !ctx['grant_choices'].includes('session'),
    verb: typeof ctx['verb'] === 'string' ? ctx['verb'] : '',
  };
}

/** 拉等你批准的操作。拉不到返回 null —— 与「一条都没有」是两件事。 */
export async function fetchApprovals(base: string): Promise<readonly PendingApproval[] | null> {
  try {
    const resp = await fetchT(base + '/api/v1/approvals', { headers: { Accept: 'application/json' } }, READ_MS);
    if (!resp.ok) {
      console.error('[hud] 拉待批操作失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    const rows = Array.isArray(body['approvals']) ? (body['approvals'] as unknown[]) : [];
    return rows.map(readApproval).filter((x): x is PendingApproval => x !== null);
  } catch (err) {
    console.error('[hud] 拉待批操作失败:', err);
    return null;
  }
}

/** 批准(按档位)/ 不要。返回后端的结论:true = 办成了;false = 后端说没成(多半是已经超时);null = 没发出去。 */
export async function decideApproval(
  base: string,
  a: PendingApproval,
  approve: boolean,
  scope: ApprovalScope,
): Promise<boolean | null> {
  try {
    const body = approve
      ? { action: 'approve', token: a.token, grant: scope, operator: 'panel' }
      : { action: 'deny', operator: 'panel', reason: '在面板上点了「不要」' };
    const resp = await fetchT(base + '/api/v1/approvals/' + encodeURIComponent(a.requestId), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(body),
    }, WRITE_MS);
    if (!resp.ok) return resp.status >= 500 ? null : false;
    const out = (await resp.json()) as Record<string, unknown>;
    return out['ok'] === true;
  } catch (err) {
    console.error('[hud] 批准 / 拒绝没发出去:', err);
    return null;
  }
}

// ── 附近的设备 ──────────────────────────────────────────────────────────────
//
// 后端:core/device_onboarding(一张候选表,各种来源都往里记)。扫到的、自己来登记的都在这里;
// 点「接入」走哪条接法由后端挑,要人做一件具体的事时把它写在 needs 里交回来。

/** 接入时要人填的一格 */
export interface NearbyInput {
  readonly name: string;
  /** 后端给的叫法;空 = 按字段名认 */
  readonly label: string;
  /** 只能从这几个里挑(空 = 随便填) */
  readonly options: readonly string[];
  readonly value: string;
}

export interface NearbyDevice {
  readonly candidateId: string;
  readonly deviceId: string;
  readonly name: string;
  /** 一句「这是什么」(安卓电视、Hue 灯桥……);自己来登记的没有 */
  readonly label: string;
  readonly deviceType: string;
  readonly address: string;
  /** 它是自己找上门来登记的,没带任何凭据 */
  readonly selfRegistered: boolean;
  /** 点了接入会怎么接 */
  readonly how: string;
  /** 正等着人做一件事:下面四项说的就是它 */
  readonly waiting: boolean;
  readonly what: string;
  readonly inputs: readonly NearbyInput[];
  readonly url: string;
  readonly commands: readonly string[];
  /** 上一次没接成的原因(空 = 没试过或没出错) */
  readonly error: string;
}

/** 接入路径名,与 SelfRegisteredPath.name 一致 */
const SELF_REGISTERED = 'self_registered';

const str = (v: unknown): string => (typeof v === 'string' ? v : '');
const arr = (v: unknown): readonly unknown[] => (Array.isArray(v) ? v : []);
const obj = (v: unknown): Record<string, unknown> => (v && typeof v === 'object' ? (v as Record<string, unknown>) : {});

function readNearbyDevice(raw: unknown): NearbyDevice | null {
  const o = obj(raw);
  const id = str(o['candidate_id']);
  if (!id || o['status'] === 'joined' || o['status'] === 'ignored') return null;
  const waiting = o['status'] === 'needs_human';
  if (o['present'] === false && !waiting) return null; // 已经不在网络里了
  const props = obj(o['properties']);
  const needs = obj(o['needs']);
  const url = str(needs['url']);
  return {
    candidateId: id,
    deviceId: str(obj(o['identity'])['device_id']) || str(o['key']),
    name: str(o['name']) || id,
    label: str(props['label']),
    deviceType: str(obj(props['registration'])['device_type']),
    address: str(arr(o['addresses'])[0]),
    selfRegistered: o['join_path'] === SELF_REGISTERED,
    how: str(o['how']),
    waiting,
    what: str(needs['what']),
    inputs: arr(needs['inputs']).map((x) => {
      const f = obj(x);
      const dflt = f['default'];
      return {
        name: str(f['name']),
        label: str(f['label']),
        options: arr(f['options']).map(String),
        value: dflt === undefined || dflt === null ? '' : String(dflt),
      };
    }),
    url: /^https?:\/\//.test(url) ? url : '',
    commands: arr(needs['commands']).map(String),
    error: o['status'] === 'failed' ? str(o['error']) : '',
  };
}

/** 拉附近的设备。拉不到返回 null —— 与「一台都没有」是两件事。 */
export async function fetchNearbyDevices(base: string): Promise<readonly NearbyDevice[] | null> {
  try {
    const resp = await fetchT(base + '/api/v1/onboarding/overview', { headers: { Accept: 'application/json' } }, READ_MS);
    if (!resp.ok) {
      console.error('[hud] 拉附近的设备失败:', resp.status);
      return null;
    }
    const body = (await resp.json()) as Record<string, unknown>;
    if (body['enabled'] === false) return [];
    const rows = arr(body['candidates']).map(readNearbyDevice).filter((x): x is NearbyDevice => x !== null);
    // 找上门来的和等着人做事的排前面,其余按名字 —— 每几秒刷新一次,不能一会儿一个样
    const first = (d: NearbyDevice): number => (d.selfRegistered ? 0 : d.waiting ? 1 : 2);
    return rows.sort((a, b) => first(a) - first(b) || a.name.localeCompare(b.name) || a.candidateId.localeCompare(b.candidateId));
  } catch (err) {
    console.error('[hud] 拉附近的设备失败:', err);
    return null;
  }
}

/** 让后端现在就扫一遍(UPnP、蓝牙、串口……;mDNS 一直在听)。扫到的下次刷新就在列表里。 */
export function scanNearby(base: string): void {
  fetchT(base + '/api/v1/onboarding/scan', { method: 'POST' }, WRITE_MS).catch((err: unknown) => {
    console.error('[hud] 让后端扫一遍失败:', err);
  });
}

export interface JoinResult {
  readonly kind: 'joined' | 'needs_human' | 'failed';
  /** 后端的话:接好之后会怎样 / 要人做什么 / 为什么没成 */
  readonly text: string;
}

/** 接别的机器要等它装好客户端、Home Assistant 第一次用某个集成要先装依赖:给足时间 */
const JOIN_MS = 360_000;

/** 接入一台。null = 请求没发出去。 */
export async function joinNearby(
  base: string,
  candidateId: string,
  inputs: Record<string, string>,
): Promise<JoinResult | null> {
  try {
    const resp = await fetchT(base + '/api/v1/onboarding/candidates/' + encodeURIComponent(candidateId) + '/join', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ inputs }),
    }, JOIN_MS);
    if (resp.status >= 500) return null;
    const body = (await resp.json()) as Record<string, unknown>;
    const outcome = obj(body['outcome']);
    const kind = outcome['kind'] === 'joined' || outcome['kind'] === 'needs_human' ? outcome['kind'] : 'failed';
    const text = str(obj(outcome['needs'])['what']) || str(outcome['error']) || str(body['error']);
    return { kind, text };
  } catch (err) {
    console.error('[hud] 接入设备失败:', err);
    return null;
  }
}

/** 不接入,以后也不再列出来。true = 记上了;false = 后端说没成;null = 没发出去。 */
export async function ignoreNearby(base: string, candidateId: string): Promise<boolean | null> {
  try {
    const url = base + '/api/v1/onboarding/candidates/' + encodeURIComponent(candidateId) + '/ignore';
    const resp = await fetchT(url, { method: 'POST', headers: { Accept: 'application/json' } }, WRITE_MS);
    if (!resp.ok) return resp.status >= 500 ? null : false;
    return ((await resp.json()) as Record<string, unknown>)['success'] === true;
  } catch (err) {
    console.error('[hud] 标记不接入失败:', err);
    return null;
  }
}

// ── 我的设备与私有网络 ────────────────────────────────────────────────────────

/** 改名 / 移除的结果:后端的话。null = 没发出去。 */
async function memberCall(base: string, id: string, init: RequestInit): Promise<Record<string, unknown> | null> {
  try {
    const resp = await fetchT(base + '/api/v1/onboarding/members/' + encodeURIComponent(id), {
      ...init,
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    }, WRITE_MS);
    return resp.status >= 500 ? null : ((await resp.json()) as Record<string, unknown>);
  } catch (err) {
    console.error('[hud] 设备改名 / 移除失败:', err);
    return null;
  }
}

export async function renameDevice(base: string, id: string, name: string): Promise<boolean | null> {
  const out = await memberCall(base, id, { method: 'PATCH', body: JSON.stringify({ name }) });
  return out === null ? null : out['success'] === true;
}

/** 移除:令牌作废、断开、退出私有网络。返回给人看的一句;空串 = 全收回了。 */
export async function removeDevice(base: string, id: string): Promise<{ ok: boolean; text: string } | null> {
  const out = await memberCall(base, id, { method: 'DELETE' });
  if (out === null) return null;
  return { ok: out['success'] === true, text: str(obj(out['tailnet'])['how_to_fix']) };
}

/** 这台电脑的私有网络。 */
export interface PrivateNetwork {
  readonly ip: string;
  /** 用 Tailscale 官方账号(不是自建的会合服务器) */
  readonly official: boolean;
  /** 填了管理密钥(或自建的):配对时直接进网,移除时从名单里一并删掉 */
  readonly managed: boolean;
  readonly joining: boolean;
  /** 正等着人登录的那一页 */
  readonly loginUrl: string;
  readonly error: string;
}

export async function fetchNetwork(base: string): Promise<PrivateNetwork | null> {
  try {
    const resp = await fetchT(base + '/api/v1/tailnet/status', { headers: { Accept: 'application/json' } }, READ_MS);
    if (!resp.ok) return null;
    const o = (await resp.json()) as Record<string, unknown>;
    const here = obj(o['this_computer']);
    return {
      ip: str(arr(here['ips'])[0]),
      official: o['official'] === true,
      managed: o['configured'] === true,
      joining: here['state'] === 'logged_out' && !o['login_url'] && str(here['control_url']) !== '',
      loginUrl: str(o['login_url']),
      error: str(o['error']),
    };
  } catch (err) {
    console.error('[hud] 拉私有网络状态失败:', err);
    return null;
  }
}

/** 让这台电脑进私有网络;要登录时后端在浏览器里打开登录页。返回要说给人听的一句,null = 没发出去。 */
export async function joinNetwork(base: string): Promise<string | null> {
  try {
    const resp = await fetchT(base + '/api/v1/tailnet/join-this-computer', { method: 'POST' }, JOIN_MS);
    if (!resp.ok) return null;
    const o = (await resp.json()) as Record<string, unknown>;
    return o['state'] === 'joined' ? '' : str(o['how_to_fix']) || str(o['detail']);
  } catch (err) {
    console.error('[hud] 加入私有网络失败:', err);
    return null;
  }
}

// ── GitHub 插件 ───────────────────────────────────────────────────────────────

/**
 * 一个装进来的 GitHub 插件。
 *
 * 形状对齐后端 manifest 的记录(``core/github_installer.py`` 的 ``record``),
 * 只挑界面真的要用的字段 —— 全盘照搬会让后端每加一个内部字段,这里就得跟着改一次。
 */
/** 三份集成契约。顺序就是安装器的判定顺序:mcp → skill → SKILL.md。 */
export const GITHUB_CONTRACT_KEYS = ['mcp', 'skill', 'skill_md'] as const;
export type GitHubContractKey = (typeof GITHUB_CONTRACT_KEYS)[number];

export interface GitHubAddon {
  readonly name: string;
  /** 后端判定的原始类型:mcp / skill / skill_md / ordinary_tool_repo。排障用。 */
  readonly type: string;
  readonly owner: string;
  readonly repo: string;
  readonly ref: string;
  readonly commit: string;
  readonly installedAt: string;
  readonly installPath: string;
  /**
   * **接入形态** —— 三档是并列的,不是"成功/降级"两档。
   *
   * · mcp      根上有 mcp_tool.json,注册成了一个 MCP 工具
   * · skill    根上有 skill.json 或 SKILL.md,注册成了一个 Skill
   * · project  哪个契约都没有 —— 以项目完整形式接进来:代码落盘,没注册成工具
   *
   * MCP / Skill 是 GitHub 项目的**交集**,不是它的定义。接一个仓库可能是为了拿它
   * 跑实验、读它、当素材。把 project 画成一种失败,等于规定了"接项目 = 接工具"。
   */
  readonly form: 'mcp' | 'skill' | 'project';
  /** 这次接入成没成。project 形态没有"注册"这一步,所以永远是 true。 */
  readonly ok: boolean;
  /** ok=false 时卡在哪一步;project 形态时是"它以什么形式接进来了"那句话。 */
  readonly formDetail: string;
  /**
   * 三个接入槽各自的实情。面板右侧把三个都摆出来,所以三个都要有据可依。
   *
   * ``present`` = 根上摆着这份契约文件;``chosen`` = 它被选中并走了注册那条路。
   * 两者不是一回事:一个仓库可能同时带 mcp_tool.json 和 skill.json,而只有前者
   * 被选中。只按 chosen 画的话,另外两个槽就会一律显示成"没有" —— 那是在替
   * 仓库说一句它没说过的话。
   */
  readonly contracts: Readonly<Record<GitHubContractKey, { present: boolean; chosen: boolean }>>;
  /** 依赖装到哪:venv / host / rejected / venv_unavailable / none。 */
  readonly depsScope: string;
  /** 依赖没装成时的原因(含 requirements.txt 被整份拒绝的那几行)。 */
  readonly depsError: string;
  /** 有没有新版。null = **还没查过**(列表平时不去问 GitHub,点了「查新版」才问)。 */
  readonly update: GitHubAddonUpdate | null;
}

/** available=有新版 · latest=已是最新 · pinned=装时指定了某个提交,不会有新版 · unknown=没查到 */
export interface GitHubAddonUpdate {
  readonly state: string;
  readonly latest: string;
  readonly reason: string;
  /** 更新就是拿这个地址再装一次。 */
  readonly url: string;
  readonly ref: string;
}

function readGitHubAddonUpdate(v: unknown): GitHubAddonUpdate | null {
  if (!v || typeof v !== 'object') return null;
  const o = v as Record<string, unknown>;
  const w = (o['update_with'] && typeof o['update_with'] === 'object' ? o['update_with'] : {}) as Record<string, unknown>;
  const s = (x: unknown): string => (typeof x === 'string' ? x : '');
  return { state: s(o['state']), latest: s(o['latest']), reason: s(o['reason']), url: s(w['url']), ref: s(w['ref']) };
}

/**
 * 形态与成败**优先读后端的 ``integration``**,读不到才退回自己推。
 *
 * 为什么留退路:``integration`` 是新加的字段,而 manifest 里躺着的是**以前装的**
 * 那些记录 —— 它们没有这个字段。不留退路的话,升级之后已经装好的插件会集体
 * 变成"认不出的形态",而它们明明好好的。
 *
 * 为什么退路**不**是默认路径:后端的判定是唯一权威。前端这份推导只是给老记录用的
 * 兼容垫片,它推不出 project 这一档(老记录里没有任何字段能区分"没有契约"和
 * "注册失败"),所以退回来的结论必然偏保守 —— 这正是它只能当垫片的原因。
 */
function readGitHubAddon(v: unknown): GitHubAddon | null {
  if (!v || typeof v !== 'object') return null;
  const o = v as Record<string, unknown>;
  if (typeof o['name'] !== 'string') return null;
  const str = (k: string): string => (typeof o[k] === 'string' ? (o[k] as string) : '');
  const sub = (k: string): Record<string, unknown> =>
    o[k] && typeof o[k] === 'object' ? (o[k] as Record<string, unknown>) : {};

  const type = str('type') || 'unknown';
  const integration = sub('integration');
  const rawForm = integration['form'];

  let form: GitHubAddon['form'];
  let ok: boolean;
  let formDetail: string;

  if (rawForm === 'mcp' || rawForm === 'skill' || rawForm === 'project') {
    form = rawForm;
    ok = integration['ok'] === true;
    formDetail = typeof integration['detail'] === 'string' ? (integration['detail'] as string) : '';
  } else {
    // 老记录的兼容垫片。按 type 认形态,按 registration+verification 认成败。
    form = type === 'mcp' ? 'mcp' : type === 'skill' || type === 'skill_md' ? 'skill' : 'project';
    const reg = sub('registration');
    const ver = sub('verification');
    // project 形态在老记录里也是 reg.success=false —— 那时它确实被当成失败记下来的。
    // 这里按形态给结论:没有契约的就不该拿"注册成没成"去判。
    ok = form === 'project' ? true : reg['success'] === true && ver['success'] === true;
    if (!ok) {
      formDetail =
        reg['success'] !== true
          ? typeof reg['error'] === 'string' && reg['error']
            ? `注册失败：${reg['error']}`
            : '注册没成功'
          : typeof ver['error'] === 'string' && ver['error']
            ? `自证失败：${ver['error']}`
            : '自证没通过';
    } else {
      formDetail = form === 'project' ? '代码已落盘，没有注册成可调用的工具' : '';
    }
  }

  // 三个槽位。老记录里没有 contracts —— 那就只能按被选中的那一个反推,
  // 另外两个照实报"不知道"(present=false + chosen=false)。这是兼容垫片能做到的
  // 全部:老记录里确实没有记下另外两份在不在。
  const rawContracts = integration['contracts'];
  const contractSrc: Record<string, unknown> =
    rawContracts && typeof rawContracts === 'object' ? (rawContracts as Record<string, unknown>) : {};
  const contracts = {} as Record<GitHubContractKey, { present: boolean; chosen: boolean }>;
  for (const key of GITHUB_CONTRACT_KEYS) {
    const slot = contractSrc[key];
    if (slot && typeof slot === 'object') {
      const o2 = slot as Record<string, unknown>;
      contracts[key] = { present: o2['present'] === true, chosen: o2['chosen'] === true };
    } else {
      contracts[key] = { present: type === key, chosen: type === key };
    }
  }

  const deps = sub('dependency_install');
  return {
    name: o['name'],
    type,
    owner: str('owner'),
    repo: str('repo'),
    ref: str('ref'),
    commit: str('commit'),
    installedAt: str('installed_at'),
    installPath: str('install_path'),
    form,
    ok,
    formDetail,
    contracts,
    depsScope: typeof deps['scope'] === 'string' ? (deps['scope'] as string) : 'none',
    depsError: typeof deps['error'] === 'string' ? (deps['error'] as string) : '',
    update: readGitHubAddonUpdate(o['update']),
  };
}

/** 装插件之前会不会先问人。由后端给 —— 前端自己按环境变量推会成为第二处权威。 */
export interface GitHubAddonStatus {
  readonly tokenConfigured: boolean;
  readonly installDir: string;
  readonly allowlist: readonly string[];
  readonly blocklist: readonly string[];
  /** allowlist=名单内直接装、名单外拒 · ask=每次都问 · unattended=一律不问 */
  readonly approvalMode: string;
}

export interface GitHubAddonPage {
  readonly addons: readonly GitHubAddon[];
  readonly status: GitHubAddonStatus | null;
}

/**
 * 拉已装插件 + 安装策略。拉不到返回 null —— 与「一个都没装」是两件事。
 * ``checkUpdates``:让后端顺便去问 GitHub 各有没有新版(只问,不更新;网慢时要等一会儿)。
 */
export async function fetchGitHubAddons(base: string, checkUpdates = false): Promise<GitHubAddonPage | null> {
  try {
    const query = checkUpdates ? '?check_updates=true' : '';
    const [listResp, statusResp] = await Promise.all([
      fetchT(
        base + '/api/v1/github/list' + query,
        { headers: { Accept: 'application/json' } },
        checkUpdates ? WRITE_MS : READ_MS,
      ),
      fetchT(base + '/api/v1/github/status', { headers: { Accept: 'application/json' } }, READ_MS),
    ]);
    if (!listResp.ok) {
      console.error('[hud] 拉 GitHub 插件失败:', listResp.status);
      return null;
    }
    const body = (await listResp.json()) as Record<string, unknown>;
    const rows = Array.isArray(body['addons']) ? (body['addons'] as unknown[]) : [];

    let status: GitHubAddonStatus | null = null;
    if (statusResp.ok) {
      const s = (await statusResp.json()) as Record<string, unknown>;
      const strs = (k: string): string[] =>
        Array.isArray(s[k]) ? (s[k] as unknown[]).filter((x): x is string => typeof x === 'string') : [];
      status = {
        tokenConfigured: s['token_configured'] === true,
        installDir: typeof s['install_dir'] === 'string' ? s['install_dir'] : '',
        allowlist: strs('allowlist'),
        blocklist: strs('blocklist'),
        approvalMode: typeof s['approval_mode'] === 'string' ? s['approval_mode'] : '',
      };
    }
    return {
      addons: rows.map(readGitHubAddon).filter((x): x is GitHubAddon => x !== null),
      status,
    };
  } catch (err) {
    console.error('[hud] 拉 GitHub 插件失败:', err);
    return null;
  }
}

/**
 * 装一个，或者只验一下地址（dry_run）。
 *
 * **被准入闸拒绝也走 ok:false** —— 那是一个结论,不是请求出错,而且后端给的那句话
 * (要人确认 / 不在名单里 / 被名单挡了)就是用户要看的,别自己编。
 *
 * 为什么没有「装下来了但没注册成功」这一路:后端在 reg/verify 任一没过时
 * 就返回 `success:false` + HTTP 400,于是那种情况本来就走 ok:false。
 * 曾经在这里写过一个 `degraded: true` 的成功分支 —— 它**永远不会被走到**,
 * 而一段永远不执行的分支会让人以为这条路被处理过了。degraded 只在
 * `/api/v1/github/list` 的记录上有意义(manifest 是在成败判定之前就写下的),
 * 那一处由 `readGitHubAddon` 负责。
 */
export async function installGitHubAddon(
  base: string,
  body: { url: string; ref?: string; type?: string; dry_run?: boolean },
): Promise<{ ok: true; name: string; dryRun: boolean; message: string } | { ok: false; reason: string }> {
  try {
    const resp = await fetchT(base + '/api/v1/github/install', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }, NO_LIMIT);
    const json = (await resp.json()) as Record<string, unknown>;
    const pick = (k: string): string => (typeof json[k] === 'string' ? (json[k] as string) : '');
    if (!resp.ok || json['success'] !== true) {
      // error → failure_reason → detail(FastAPI 的校验错误走这个)→ 兜底的状态码。
      // 顺序是有意的:越靠前的越具体,而具体的那句才是能拿去排查的。
      const reason =
        pick('error') || pick('failure_reason') || pick('detail') || `后端拒绝了（HTTP ${resp.status}）`;
      return { ok: false, reason };
    }
    return {
      ok: true,
      name: pick('name'),
      dryRun: json['dry_run'] === true,
      message: pick('message'),
    };
  } catch (err) {
    return { ok: false, reason: `发不出去：${String(err)}` };
  }
}

/** 卸一个（连同它装在 data/github_addons 下的那份副本）。 */
export async function uninstallGitHubAddon(base: string, name: string): Promise<boolean> {
  try {
    const resp = await fetchT(base + '/api/v1/github/uninstall', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    }, WRITE_MS);
    if (!resp.ok) return false;
    const json = (await resp.json()) as Record<string, unknown>;
    return json['success'] === true;
  } catch (err) {
    console.error('[hud] 卸载插件失败:', err);
    return false;
  }
}
