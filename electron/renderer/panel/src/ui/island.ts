/**
 * 右上那块岛:感知与设备。
 *
 * 它是**同一个元素自己长大**,不是弹出来一个新浮层 —— 宽、高、圆角连续
 * 过渡,内容交叉淡入。弹出会让人觉得来了个新东西,而它其实一直在那儿。
 *
 * 状态**不用点**,用**深度**:在线的浮起来(柔影 + 顶边受光),降级的几乎
 * 贴平,离线的沉进表面(只剩凹槽,没有影子)。状态就是它离墙多远。
 *
 * 活跃**不用闪**,用**光的行走**:一道细光斜掠而过,忙就掠得频繁、闲就
 * 几秒才飘一次。这是 Weiser 与 Brown 那根 Dangling String 的做法 ——
 * 屏幕上的符号需要解读,而这种东西跟人的周边视觉阻抗匹配得更好:
 * 忙不忙是**余光里感觉到**的,不是读出来的。
 *
 * 收起态那枚药丸里是**连着的设备各自的样子**(电脑、手机、手表的线描):连着的实,看得到没连着的淡,
 * 在做事的最深;不在的不画。右边跟一句「2 件」= 手上同时有几件事。感知按停时换成一枚闭着的眼睛打头。
 *
 * 展开先写手上的事(哪件、用着哪几台、到第几步),再是每台设备怎么样。改名、移除在「全部设置」的
 * 「我的设备」里做,这里有一个「管理」直达。
 */
import type { AmbientAction, DeviceRow, ModalityView, PerceptionView, TierView, WorkRow } from '../types';
import { deviceIcon, deviceNote } from './device_words';
import { POSE_WORD, createPet } from './pet';
import type { PetLive } from './pet';
import { modelLabel } from './model_name';

/** 双模型档里那两位的中文名。后端给的是 perception / reasoning / both。 */
const ROLE_LABEL: Record<string, string> = {
  perception: '感知位',
  reasoning: '推理位',
  both: '一位全包',
};

const MODALITY_LABEL: Record<string, string> = {
  screen: '屏幕',
  camera: '摄像头',
  microphone: '麦克风',
  system_audio: '系统声',
};

/** 这一档对人的意思。**每一档都得说得出口**,否则五档等于没分。 */
function modalityNote(m: ModalityView): string {
  switch (m.state) {
    case 'live':
      return '在收';
    case 'idle':
      return m.signal_age_s === null ? '通着，还没来过信号' : `静了 ${Math.round(m.signal_age_s)} 秒`;
    case 'suppressed':
      return '它在说话，这拍不听自己';
    case 'paused':
      return '你按了暂停';
    case 'unavailable':
      return '这台机器没有这条通路';
    default:
      return '';
  }
}

/**
 * 展开态里的一行。
 *
 * **前面不放小方格。** 从前每行前面有一枚代表状态的小方块(离墙多远 = 什么状态),
 * 于是一行 36px、两行文字、左边还占 26px 的图标槽。四条感知加七台设备摆下来,
 * 整块岛就被撑满了,而它要说的事其实只有「谁是什么状态」。
 *
 * 现在照着系统设置面板那种排法:**名字在左,状态在右,一行说完**。方格撤了没有
 * 丢事实 —— 那枚方块讲的每一档本来就有一句话(在收 / 你按了暂停 / 这台机器没有
 * 这条通路……),话一直在右边写着,只是从前被挤到第二行去了。
 */
function unit(name: string, note: string, active: boolean, muted: boolean, icon?: SVGElement): HTMLElement {
  const row = document.createElement('span');
  row.className = 'unit';
  if (icon) row.append(icon);
  const n = document.createElement('span');
  n.className = 'unit-name';
  n.textContent = name;
  const s = document.createElement('span');
  s.className = 'unit-note';
  s.textContent = note;
  s.title = note;
  if (active) s.dataset['active'] = 'true';
  // 这一条不通 / 没有。**不是把整行调暗** —— 调暗了会被读成「不重要」,
  // 而「这台机器没有摄像头」恰恰是要看见的事实。只把状态那半边标出来。
  if (muted) row.dataset['off'] = 'true';
  row.append(n, s);
  return row;
}

export interface IslandHandles {
  readonly root: HTMLElement;
  render(
    perception: PerceptionView | null,
    devices: readonly DeviceRow[],
    works: readonly WorkRow[],
    tiers: TierView | null,
    privacyBusy: boolean,
    open: boolean,
    now: { phase: PetLive['phase']; activity: string },
  ): void;
  /** 展开后与左边卡片区顶对齐,至少等高。 */
  setHeight(px: number, room: number): void;
}

export interface IslandCallbacks {
  onToggle(): void;
  /** 按停 / 恢复桌面感知 —— 见下方说明。 */
  onPrivacy(paused: boolean): void;
  /** 去「全部设置」里的「我的设备」 */
  onManage(): void;
}

export function createIsland(cb: IslandCallbacks): IslandHandles {
  const island = document.createElement('button');
  island.className = 'island';
  island.type = 'button';
  island.setAttribute('aria-label', '感知与设备');

  const mini = document.createElement('span');
  mini.className = 'island-view island-mini';
  const miniWorks = document.createElement('span');
  miniWorks.className = 'mini-works';

  const full = document.createElement('span');
  full.className = 'island-view island-full';
  const perKey = document.createElement('span');
  perKey.className = 'sec-key';
  const perCount = document.createElement('b');

  /**
   * 「别看了」。岛上能改变什么的只有它(「管理」只是带你去设置页)。
   *
   * 破一次「岛是状态面不是控制面」的例,理由是这个动作与别的设置不同类:
   * 它要的是**此刻立刻生效**,而不是「改个配置等它生效」。要人先开设置浮层、
   * 再翻到感知那一栏、再找到某个键 —— 想遮住摄像头的那几秒里,这条路太长了。
   *
   * 它就摆在四条感知通路的正上方:要停的东西和停它的开关在同一处,不用回想
   * 「这个开关管的是哪几条」。
   */
  const privacy = document.createElement('button');
  privacy.className = 'privacy-btn';
  privacy.type = 'button';
  privacy.addEventListener('click', (e) => {
    // 岛自己那个「点哪儿都收起」的监听在外层。不拦住的话,按一下暂停顺手
    // 把岛关了 —— 而这一按恰恰是最需要看见结果的一按。
    e.stopPropagation();
    if (privacy.disabled) return;
    cb.onPrivacy(privacy.dataset['paused'] !== 'true');
  });

  perKey.append(document.createTextNode('感知'), privacy, perCount);
  const perGrid = document.createElement('span');
  perGrid.className = 'per-grid';
  const devKey = document.createElement('span');
  devKey.className = 'sec-key dev-key';
  const devCount = document.createElement('b');
  const manage = document.createElement('button');
  manage.className = 'privacy-btn';
  manage.type = 'button';
  manage.textContent = '管理';
  manage.addEventListener('click', (e) => {
    e.stopPropagation();
    cb.onManage();
  });
  devKey.append(document.createTextNode('设备'), manage, devCount);
  const devList = document.createElement('span');
  devList.className = 'dev-list';

  // 展开态最下面一行:此刻在跑哪一档、哪两个型号。**只读。**
  //
  // 换档在设置浮层那边(那里能看见一共有几档、哪几档这台机器跑不动)。这里只
  // 回答「现在是什么」—— 岛是状态面,不是控制面;把换档也塞进来的话,人会在
  // 余光里误触一次代价很大的操作(驱逐旧模型、拉新模型、热刷 LLM 路由)。
  const brainKey = document.createElement('span');
  brainKey.className = 'sec-key brain-key';
  const brainTier = document.createElement('b');
  brainKey.append(document.createTextNode('本机模型'), brainTier);
  const brainLine = document.createElement('span');
  brainLine.className = 'brain-line';

  // 展开之后把那一拍**说成话**。收起态只有一道光:光讲得出「往外还是往内」,
  // 讲不出「为什么」。后端把理由原文一起发来了(已截断到 200 字),这儿是它
  // 唯一放得下的地方。
  const wakeKey = document.createElement('span');
  wakeKey.className = 'sec-key brain-key';
  const wakeWord = document.createElement('b');
  wakeKey.append(document.createTextNode('自发注意力'), wakeWord);
  const wakeLine = document.createElement('span');
  wakeLine.className = 'brain-line';

  /**
   * 那只小东西坐在这一栏右边。
   *
   * 它跟左边那两行讲的是**同一件事**,不是另一份数据 —— 脸讲得快(眼睛闭没闭、
   * 身子探没探,不用读),字讲得准(为什么这么决定)。两边都从同一帧来,
   * 所以不会出现「脸上笑着而字写着已暂停」那种两处不一致。
   */
  const pet = createPet();
  const wakeWrap = document.createElement('span');
  wakeWrap.className = 'wake-wrap';
  const wakeText = document.createElement('span');
  wakeText.className = 'wake-text';
  wakeText.append(wakeKey, wakeLine);
  wakeWrap.append(wakeText, pet.root);

  full.append(devKey, devList, perKey, perGrid, brainKey, brainLine, wakeWrap);

  island.append(mini, full);

  // 展开之后点它任何一处都收回去。挡住内部点击的话就永远关不上 ——
  // 因为展开态整个内部就是那一层。
  //
  // stopPropagation 是必须的:document 上那个「点别处收起」的监听器会收到
  // 同一次冒泡上来的 click,于是刚展开就被自己关掉 —— 看起来是「点了没反应」。
  island.addEventListener('click', (e) => {
    e.stopPropagation();
    cb.onToggle();
  });

  function render(
    perception: PerceptionView | null,
    devices: readonly DeviceRow[],
    works: readonly WorkRow[],
    tiers: TierView | null,
    privacyBusy: boolean,
    open: boolean,
    /** 此刻这一帧的主轴与阈限内容 —— 那只小东西的底子靠这两位实时动起来。 */
    now: { phase: PetLive['phase']; activity: string },
  ): void {
    island.dataset['open'] = String(open);

    // **停没停这件事只有一个权威:posture 帧。**
    //
    // `perception.privacy_paused` 每一帧都带着。面板另外攒一份(启动时问一次
    // HTTP、点一下改一次)就是同一个事实两处各存 —— 别处按停之后帧里说停了、
    // 四条通路画成 paused,而按钮还写着「暂停感知」。这里直接读那一份。
    //
    // 三态,不是两态。`perception` 为 null = **还没收到过帧**:那时按钮不该说
    // 「正在采」,也不该说「已暂停」—— 说错任何一边都比说「不知道」糟。
    const paused = perception === null ? null : perception.privacy_paused;
    privacy.dataset['paused'] = String(paused === true);
    privacy.dataset['unknown'] = String(paused === null);
    privacy.disabled = paused === null || privacyBusy;
    privacy.textContent =
      paused === null ? '状态未知' : privacyBusy ? '…' : paused ? '已暂停 · 点恢复' : '暂停感知';
    privacy.title =
      paused === null
        ? '还没收到过感知帧 —— 停没停不知道'
        : paused
          ? '感知已停:屏幕/摄像头/麦克风/系统声都不再采,缓存已清空'
          : '立刻停止采集并清空缓存（环境循环、电脑操作、会话记忆、多模态注入同时失明）';
    privacy.setAttribute('aria-pressed', String(paused === true));
    island.setAttribute('aria-expanded', String(open));

    perGrid.replaceChildren();
    devList.replaceChildren();

    // 感知恒定四条。**缺的那条以 unavailable 出现,不是从队列里消失** ——
    // 遍历一个长度会变的数组,就永远画不出「这一侧没有」。
    const modalities = perception?.modalities ?? [];
    for (const m of modalities) {
      perGrid.append(
        unit(
          MODALITY_LABEL[m.modality] ?? m.modality,
          modalityNote(m),
          m.state === 'live',
          m.state === 'unavailable',
        ),
      );
    }
    const live = modalities.filter((m) => m.state === 'live').length;
    // 「四条都没在收」和「这条链路压根没建起来」是两件事。
    //
    // 后端如实报着 perception.source = 'unwired',而这行字原先只按数量算,
    // 于是两种情形写出来一模一样是 `0 / 4 在收` —— 看着像此刻恰好安静,其实是
    // 桌面壳一帧都没推过。契约特地分了这两个值,面板不能在最后一步把它抹平。
    const wired = perception !== null && perception.source === 'live';
    perCount.textContent = !modalities.length
      ? '未接'
      : wired
        ? `${live} / ${modalities.length} 在收`
        : `${modalities.length} 条 · 还没接上`;
    perKey.dataset['unwired'] = String(modalities.length > 0 && !wired);

    // 上一拍自发注意力决定了什么。**只在展开态写着** —— 收起态那枚药丸归星系,
    // 别的什么都不放。
    const act: AmbientAction | null = perception === null ? null : perception.ambient_action;
    const why = perception === null ? '' : perception.ambient_rationale;
    wakeWord.textContent = act === null ? '未接' : POSE_WORD[act] ?? '还没决策过';
    wakeKey.dataset['unwired'] = String(act === null);
    wakeLine.textContent =
      act === null
        ? '还没收到过感知帧 —— 上一拍决定了什么不知道'
        : why || (act === 'none' ? '这条会话里它还没自己动过念头' : '后端没给理由');
    wakeLine.title = wakeLine.textContent;
    // 理由是空串时那行写的是替代话,不是后端原文 —— 降级留痕。
    wakeLine.dataset['unwired'] = String(act === null || (act !== 'none' && !why));
    // 脸和话同一帧喂,两处不会讲岔。推导用三只桌宠共用的那一份(pet_state.js),
    // 与覆盖层、托盘那两只一模一样 —— 「在不在收」「睁没睁」都是三态,不知道就是不知道。
    pet.render(
      globalThis.PetState.derive({ lifecycle: now.phase, liminal_activity: now.activity, perception }),
    );

    const nameOf = (id: string): string => devices.find((d) => d.id === id)?.name ?? '';
    for (const w of works) {
      const where = w.devices.map(nameOf).filter(Boolean).join('、');
      const row = unit(
        w.title,
        [where, w.waiting ? '等你回话' : w.of ? `${w.steps} / ${w.of} 步` : w.steps ? `做了 ${w.steps} 步` : '刚开始'].filter(Boolean).join(' · '),
        true,
        false,
      );
      row.classList.add('work');
      row.title = w.title;
      devList.append(row);
    }
    for (const d of devices) {
      devList.append(unit(d.name, deviceNote(d), d.doing.length > 0, d.state === 'offline', deviceIcon(d.kind)));
    }
    const online = devices.filter((d) => d.state === 'online').length;
    const inHand = works.length ? `同时 ${works.length} 件` : '';
    devCount.textContent = devices.length ? [`${online} 台连着`, inHand].filter(Boolean).join(' · ') : '未接';

    // 收起态:同一种设备只画一枚,取其中最实的那一档 —— 不让人去数有几台。
    const DEPTH: Record<DeviceRow['state'], number> = { offline: 0, seen: 1, online: 2 };
    const kinds = new Map<string, number>();
    for (const d of devices) {
      const depth = d.doing.length ? 3 : DEPTH[d.state];
      if (depth) kinds.set(d.kind, Math.max(depth, kinds.get(d.kind) ?? 0));
    }
    miniWorks.textContent = works.length ? `${works.length} 件` : '';
    mini.replaceChildren(
      ...(paused === true ? [closedEye()] : []),
      ...[...kinds].map(([kind, depth]) => {
        const icon = deviceIcon(kind);
        icon.dataset['depth'] = String(depth);
        return icon;
      }),
      miniWorks,
    );

    // **感知停没停,收起态必须说得出口。**
    //
    // 人按下它,是因为此刻不想被看/被听。药丸上是那枚闭着的眼睛,读屏和指针停上去是这句话。
    // `paused` 是上面那一份 —— 停没停的唯一权威是 posture 帧,这里不另算一遍。
    const senseWord =
      paused === true
        ? '感知已暂停'
        : perception === null
          ? '还没收到过感知帧'
          : !wired && modalities.length > 0
            ? '感知还没接上'
            : '';

    island.setAttribute(
      'aria-label',
      [
        '感知与设备',
        senseWord,
        devices.length ? `${online} 台连着` : '',
        inHand,
        act === null ? '' : POSE_WORD[act] ?? '',
      ]
        .filter(Boolean)
        .join(' · '),
    );
    island.title = [senseWord, inHand].filter(Boolean).join(' · ');

    // 本机模型那一行。**三种状态各写各的话**:
    //   null      —— 没拉到目录。不是「没有档位」,别写成空白。
    //   有 current —— 写出档位标签和两位实际在跑的型号。「C 档」三个字说不出
    //                在跑哪两个模型,而那才是人想确认的东西。
    //   current 空 —— 拉到了目录但一档都没选定。这也得说出来。
    if (tiers === null) {
      brainTier.textContent = '读不到';
      brainKey.dataset['unwired'] = 'true';
      brainLine.textContent = '拿不到档位目录 —— 后端没接上';
      brainLine.dataset['unwired'] = 'true';
      brainLine.title = '';
    } else {
      const cur = tiers.tiers.find((t) => t.key === tiers.current);
      const bad = !!cur && (cur.fit === 'no_gpu' || cur.fit === 'insufficient_vram');
      brainTier.textContent = cur
        ? `${cur.key} 档`
        : tiers.current
          ? `${tiers.current} 档?`
          : '未选定';
      brainKey.dataset['unwired'] = String(!cur || bad);

      // 型号名一行摆完,摆不下就省略 —— 全称在 title 里,也在设置浮层那一行里
      // 完整写着。**岛是余光扫一眼的地方**,不该为两个型号 id 吃掉设备列表三分之一
      // 的高度(它先前正是这么干的:设备列表从 123px 缩到 73px,四台只露两台)。
      const slots = tiers.slots
        .filter((x) => x.model)
        .map((x) => `${ROLE_LABEL[x.role] ?? x.role} ${modelLabel(x.model)}`);
      const detail = cur
        ? slots.length
          ? slots.join(' · ')
          : cur.label
        : tiers.current
          ? '目录里没有这一档'
          : '还没选定档位';
      // 装不下也要说 —— 岛上写着「C 档」而这台机器跑不动 C,是最难查的那种误导。
      brainLine.textContent = bad ? `${cur!.fitReason} · ${detail}` : detail;
      brainLine.title = detail;
      brainLine.dataset['unwired'] = String(!cur || bad);
    }
  }

  /** 内容比卡片区高就长高一点(到 `room` 为止,别盖住输入框),再多才自己滚。 */
  function setHeight(px: number, room: number): void {
    if (px <= 60) return;
    const need = wakeWrap.offsetTop + wakeWrap.offsetHeight + 13;
    island.style.setProperty('--island-h', `${Math.round(Math.max(px, Math.min(need, room)))}px`);
  }

  return { root: island, render, setHeight };
}

/** 感知按停:一枚闭着的眼睛 */
function closedEye(): SVGSVGElement {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 16 16');
  svg.setAttribute('class', 'dev-icon');
  svg.dataset['depth'] = '3';
  svg.innerHTML = '<path d="M2 7c1.6 2.2 3.6 3.3 6 3.3S12.4 9.2 14 7M4 9.3 2.9 11M8 10.3v2M12 9.3 13.1 11"/>';
  return svg;
}
