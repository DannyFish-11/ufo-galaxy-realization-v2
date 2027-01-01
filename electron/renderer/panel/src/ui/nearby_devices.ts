/**
 * 「还没接进来的」—— 紧跟在「我的设备」(my_devices.ts)下面,**所有种类的设备都在这一个列表里**。
 *
 * 扫到的(电视、灯、插座、打印机、Home Assistant、别的电脑、插在本机的串口设备……)和自己找上门来登记的,
 * 一台一行。点「接入」以后走哪条接法由后端挑(`core/device_onboarding`),一条不通自动换下一条;真要人做一件事时
 * (登录一次、填设备上的码、在那台机器上跑一条命令),就在这一行里做完。
 *
 * - 点了之后的结论由后端说。没成就说没成和原因,不先把那一行抹掉。
 * - 列表每隔几秒刷新;**正在填的那一行不重画** —— 内容没变就沿用原来那个元素。
 */
import type { NearbyDevice, NearbyInput } from '../transport';

export interface NearbyDevicesCallbacks {
  onJoin(candidateId: string, inputs: Record<string, string>): void;
  onIgnore(candidateId: string): void;
}

export interface NearbyDevicesHandles {
  readonly root: HTMLElement;
  /** *busyId*:正在接的那一台;空 = 没有 */
  render(rows: readonly NearbyDevice[] | null, busyId: string, notice: string): void;
}

/** 设备自己报的类型 → 人话。认不出的照原样显示 */
const TYPE_TEXT: Record<string, string> = {
  android: '安卓手机',
  ios: '苹果手机',
  wearos: '手表',
  windows: 'Windows 电脑',
  windows_laptop: '笔记本',
  windows_desktop: '电脑',
  linux: 'Linux 机器',
  macos: 'Mac',
};

const SECRET = /pass|secret|token|private_key/i;

export function createNearbyDevices(cb: NearbyDevicesCallbacks): NearbyDevicesHandles {
  const root = document.createElement('section');
  root.className = 'sf-sec up-sec nearby';
  root.hidden = true;

  const head = document.createElement('h3');
  head.className = 'sf-sec-head';
  const title = document.createElement('span');
  title.textContent = '还没接进来的';
  const count = document.createElement('b');
  head.append(title, count);

  const hint = document.createElement('p');
  hint.className = 'up-hint';
  hint.textContent = '同一个网络、私有网络里看到的，和自己来登记的。认得就点「接入」,怎么接由系统挑;不认得就点「不接入」,以后不再列出来。';

  const notice = document.createElement('div');
  notice.className = 'up-notice';
  notice.hidden = true;

  const list = document.createElement('div');
  list.className = 'up-list';

  root.append(head, hint, notice, list);

  function button(text: string, busy: boolean, onClick: () => void): HTMLButtonElement {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'up-btn';
    b.textContent = text;
    b.disabled = busy;
    b.addEventListener('click', onClick);
    return b;
  }

  function field(f: NearbyInput): { row: HTMLElement; control: HTMLInputElement | HTMLSelectElement } {
    const row = document.createElement('label');
    row.className = 'sf-row up-row';
    const label = document.createElement('span');
    label.className = 'up-label';
    label.textContent = f.label || f.name;
    let control: HTMLInputElement | HTMLSelectElement;
    if (f.options.length > 0) {
      control = document.createElement('select');
      control.append(...f.options.map((o) => new Option(o, o)));
    } else {
      control = document.createElement('input');
      control.type = SECRET.test(f.name) ? 'password' : 'text';
      control.autocomplete = 'off';
    }
    control.className = 'sf-input up-input';
    control.name = f.name;
    if (f.value) control.value = f.value;
    row.append(label, control);
    return { row, control };
  }

  function card(d: NearbyDevice, busy: boolean): HTMLElement {
    const el = document.createElement('div');
    el.className = 'up-card';
    // 自己找上门来的那类没有任何凭据,名字也是它自己报的:用提醒的颜色
    el.dataset['state'] = d.selfRegistered ? 'unverified' : d.waiting ? 'declared' : 'seen';

    const top = document.createElement('div');
    top.className = 'up-top';
    const dot = document.createElement('span');
    dot.className = 'up-dot';
    const name = document.createElement('b');
    name.textContent = d.name;
    const state = document.createElement('span');
    state.className = 'up-state';
    state.textContent = d.label || TYPE_TEXT[d.deviceType] || d.deviceType;
    top.append(dot, name, state);

    const meta = document.createElement('span');
    meta.className = 'up-meta';
    const said = busy
      ? '正在接入……'
      : d.waiting
        ? d.what
        : d.error
          ? `上次没接成：${d.error}`
          : d.selfRegistered
            ? `它自己来登记的，设备号 ${d.deviceId}`
            : d.how;
    meta.textContent = [d.address, said].filter(Boolean).join(' · ');
    el.append(top, meta);

    if (d.waiting && d.commands.length > 0) {
      const cmds = document.createElement('div');
      cmds.className = 'up-models';
      for (const text of d.commands) {
        const c = document.createElement('code');
        c.textContent = text;
        c.title = '点一下复制';
        c.addEventListener('click', () => void navigator.clipboard?.writeText(text));
        cmds.append(c);
      }
      el.append(cmds);
    }

    const acts = document.createElement('div');
    acts.className = 'up-acts';
    const fields = d.waiting ? d.inputs.map(field) : [];
    if (fields.length > 0) {
      const form = document.createElement('form');
      form.className = 'up-form';
      form.append(...fields.map((f) => f.row));
      form.addEventListener('submit', (e) => {
        e.preventDefault();
        cb.onJoin(d.candidateId, Object.fromEntries(fields.map((f) => [f.control.name, f.control.value])));
      });
      const go = button('接入', busy, () => undefined);
      go.type = 'submit';
      go.classList.add('ap-primary');
      acts.append(go);
      form.append(acts);
      el.append(form);
    } else {
      if (d.waiting && d.url) {
        const open = document.createElement('a');
        open.className = 'up-btn ap-primary';
        open.href = d.url;
        open.target = '_blank';
        open.rel = 'noreferrer';
        open.textContent = '打开网页';
        acts.append(open);
      }
      const go = button(d.waiting || d.error ? '再试一次' : '接入', busy, () => cb.onJoin(d.candidateId, {}));
      if (!d.waiting) go.classList.add('ap-primary');
      acts.append(go);
      el.append(acts);
    }
    acts.append(button('不接入', busy, () => cb.onIgnore(d.candidateId)));
    return el;
  }

  /** 每一行上次画的是什么。内容没变就用原来的元素:人可能正在里面打字 */
  let drawn = new Map<string, { sign: string; el: HTMLElement }>();

  function render(rows: readonly NearbyDevice[] | null, busyId: string, text: string): void {
    notice.hidden = !text;
    notice.textContent = text;
    // 拉不到:只在刚操作过(有话要说)时露出来 —— 开机拉一次没拉到,不该凭空多出一段「后端没接上」。
    root.hidden = !text && (rows === null || rows.length === 0);
    count.textContent = rows === null ? '' : String(rows.length);
    const next = new Map<string, { sign: string; el: HTMLElement }>();
    for (const d of rows ?? []) {
      const busy = busyId === d.candidateId;
      const sign = JSON.stringify([d, busy]);
      const old = drawn.get(d.candidateId);
      next.set(d.candidateId, old?.sign === sign ? old : { sign, el: card(d, busy) });
    }
    drawn = next;
    const els = [...next.values()].map((x) => x.el);
    // 只动变了的那几行:把留着的元素重新插一遍,正在打字的那一格就丢了焦点
    for (const old of [...list.children]) if (!els.includes(old as HTMLElement)) old.remove();
    els.forEach((el, i) => {
      if (list.children[i] !== el) list.insertBefore(el, list.children[i] ?? null);
    });
  }

  return { root, render };
}
