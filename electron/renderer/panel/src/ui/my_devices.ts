/**
 * 「我的设备」—— 「全部设置」最上面一段:接进来的每一台,和它们之间那张私有网络。
 *
 * 改名、移除都在这里做完,不用去 Tailscale 的网页。还没接进来的在紧挨着的下一段(nearby_devices.ts)。
 *
 * - 移除要按两下:第一下变成「真的移除」,几秒没按就退回去。收回了什么由后端说,照写。
 * - 列表一直在刷新;正在改的那个名字不会被抹掉(内容没变的行沿用原来的元素)。
 */
import type { PrivateNetwork } from '../transport';
import type { DeviceRow } from '../types';
import { deviceIcon, deviceNote } from './device_words';

/** 与后端 core/device_onboarding/board.py::THIS_COMPUTER 一致 */
export const THIS_COMPUTER = 'desktop_local';

export interface MyDevicesCallbacks {
  onRename(id: string, name: string): void;
  onRemove(id: string): void;
  /** 让这台电脑进私有网络(要登录时后端会打开登录页) */
  onJoinNetwork(): void;
  onSaveKey(key: string): void;
}

export interface MyDevicesHandles {
  readonly root: HTMLElement;
  render(rows: readonly DeviceRow[], net: PrivateNetwork | null, busyId: string, notice: string): void;
}

const CONFIRM_MS = 4000;

export function createMyDevices(cb: MyDevicesCallbacks): MyDevicesHandles {
  const root = document.createElement('section');
  root.className = 'sf-sec up-sec mine';

  const head = document.createElement('h3');
  head.className = 'sf-sec-head';
  const title = document.createElement('span');
  title.textContent = '我的设备';
  const count = document.createElement('b');
  head.append(title, count);

  const notice = document.createElement('div');
  notice.className = 'up-notice';

  const list = document.createElement('div');
  list.className = 'up-list';

  // ── 私有网络:一行说清现在怎么样,要人做的那件事就在旁边 ──
  const net = document.createElement('div');
  net.className = 'up-card net-card';
  const netTop = document.createElement('div');
  netTop.className = 'up-top';
  const netName = document.createElement('b');
  netName.textContent = '出门也能连';
  const netState = document.createElement('span');
  netState.className = 'up-state';
  netTop.append(netName, netState);
  const netMeta = document.createElement('span');
  netMeta.className = 'up-meta';
  const join = button('登录', () => cb.onJoinNetwork());
  join.classList.add('ap-primary');
  const keyForm = document.createElement('form');
  keyForm.className = 'net-key';
  const key = document.createElement('input');
  key.className = 'sf-input up-input';
  key.type = 'password';
  key.name = 'tailscale_key';
  key.autocomplete = 'off';
  key.placeholder = '管理密钥（选填）';
  const saveKey = button('保存', () => undefined);
  saveKey.type = 'submit';
  keyForm.append(key, saveKey);
  keyForm.addEventListener('submit', (e) => {
    e.preventDefault();
    if (!key.value.trim()) return;
    cb.onSaveKey(key.value.trim());
    key.value = '';
  });
  const netActs = document.createElement('div');
  netActs.className = 'up-acts';
  netActs.append(join, keyForm);
  net.append(netTop, netMeta, netActs);

  root.append(head, notice, list, net);

  function button(text: string, onClick: () => void): HTMLButtonElement {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'up-btn';
    b.textContent = text;
    b.addEventListener('click', onClick);
    return b;
  }

  function card(d: DeviceRow): { el: HTMLElement; update(d: DeviceRow, busy: boolean): void } {
    const el = document.createElement('div');
    el.className = 'up-card';
    const top = document.createElement('div');
    top.className = 'up-top';
    const name = document.createElement('b');
    const state = document.createElement('span');
    state.className = 'up-state';
    const acts = document.createElement('div');
    acts.className = 'mine-acts';
    top.append(deviceIcon(d.kind), name, state, acts);
    el.append(top);
    let now = d;

    const rename = button('改名', () => {
      const form = document.createElement('form');
      form.className = 'mine-name';
      const input = document.createElement('input');
      input.className = 'sf-input up-input';
      input.name = 'device_name';
      input.maxLength = 40;
      input.value = now.name;
      form.append(input);
      const done = (): void => form.replaceWith(name);
      form.addEventListener('submit', (e) => {
        e.preventDefault();
        if (input.value.trim() !== now.name) cb.onRename(now.id, input.value.trim());
        done();
      });
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
          e.stopPropagation(); // 只退出改名,不关整个设置
          done();
        }
      });
      name.replaceWith(form);
      input.select();
    });
    acts.append(rename);

    if (d.id !== THIS_COMPUTER) {
      let sure = 0;
      const remove = button('移除', () => {
        if (sure) {
          window.clearTimeout(sure);
          cb.onRemove(now.id);
        } else remove.textContent = '真的移除';
        sure = window.setTimeout(() => {
          sure = 0;
          remove.textContent = '移除';
        }, CONFIRM_MS);
      });
      remove.classList.add('up-danger');
      acts.append(remove);
    }

    return {
      el,
      update(next, busy) {
        now = next;
        name.textContent = next.name;
        state.textContent = [deviceNote(next), next.id !== THIS_COMPUTER && next.away ? '出门能连' : '']
          .filter(Boolean)
          .join(' · ');
        el.dataset['state'] = next.state;
        for (const b of acts.querySelectorAll('button')) b.disabled = busy;
      },
    };
  }

  const cards = new Map<string, ReturnType<typeof card>>();

  function render(rows: readonly DeviceRow[], network: PrivateNetwork | null, busyId: string, text: string): void {
    notice.hidden = !text;
    notice.textContent = text;
    count.textContent = rows.length ? String(rows.length) : '';
    for (const [id, c] of cards) {
      if (rows.some((d) => d.id === id)) continue;
      c.el.remove();
      cards.delete(id);
    }
    rows.forEach((d, i) => {
      let c = cards.get(d.id);
      if (!c) cards.set(d.id, (c = card(d)));
      c.update(d, busyId === d.id);
      if (list.children[i] !== c.el) list.insertBefore(c.el, list.children[i] ?? null);
    });
    renderNetwork(network, busyId === THIS_COMPUTER);
  }

  function renderNetwork(n: PrivateNetwork | null, busy: boolean): void {
    net.hidden = n === null;
    if (n === null) return;
    netState.textContent = n.ip ? '已连上' : n.loginUrl ? '等你登录' : n.joining ? '正在连' : '还没打开';
    netMeta.textContent = n.ip
      ? `智能体在私有网络里的地址 ${n.ip}，它搬到别的电脑，地址跟着走` +
        (n.official && !n.managed ? '。不填管理密钥也能用：新设备各登录一次；移除的设备会留在 Tailscale 的名单里，但连不进来' : '')
      : n.error || (n.official ? '用 Tailscale 账号登录一次，手机、手表在外面也连得上这台电脑' : '');
    join.hidden = Boolean(n.ip);
    join.textContent = n.loginUrl ? '重新打开登录页' : n.official ? '登录' : '连接';
    join.disabled = busy;
    keyForm.hidden = !n.official || n.managed;
    saveKey.disabled = busy;
  }

  return { root, render };
}
