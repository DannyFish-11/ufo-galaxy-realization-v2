/**
 * 一台设备怎么画、怎么说 —— 岛上和「全部设置」里用同一份,两处不会讲岔。
 */
import type { DeviceRow } from '../types';

/** 每种设备一枚线描的样子,16 × 16 */
const SHAPES: Record<string, string> = {
  computer: '<rect x="1.75" y="2.75" width="12.5" height="8.5" rx="1.25"/><path d="M5.5 13.75h5M8 11.25v2.5"/>',
  phone: '<rect x="4.25" y="1.5" width="7.5" height="13" rx="1.75"/><path d="M7 12.4h2"/>',
  watch: '<circle cx="8" cy="8" r="3.9"/><path d="M6 4.4 6.5 1.5h3L10 4.4M6 11.6l.5 2.9h3l.5-2.9"/>',
  carrier: '<rect x="2" y="3" width="12" height="4" rx="1"/><rect x="2" y="9" width="12" height="4" rx="1"/><path d="M4.5 5h.01M4.5 11h.01"/>',
  home: '<path d="M2.5 7.5 8 2.75l5.5 4.75M4 6.5v6.75h8V6.5"/>',
  device: '<rect x="2.5" y="2.5" width="11" height="11" rx="2.5"/>',
};
SHAPES['worker'] = SHAPES['carrier']!;

export function deviceIcon(kind: string): SVGSVGElement {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 16 16');
  svg.setAttribute('class', 'dev-icon');
  svg.setAttribute('aria-hidden', 'true');
  svg.innerHTML = SHAPES[kind] ?? SHAPES['device']!;
  return svg;
}

/** 现在经哪条路连着。本机不说;认不出的不硬编 */
const PATH_TEXT: Record<string, string> = {
  lan: '同一个网络',
  tailnet: '私有网络',
  internet: '公网',
  bus: '消息总线',
};

/** 一句话:它此刻怎么样。 */
export function deviceNote(d: DeviceRow): string {
  if (d.state === 'offline') return d.lastSeenS === null ? '从没连上过' : `没连着 · 上次 ${formatAgo(d.lastSeenS)}`;
  if (d.state === 'seen') return '看得到，没连着';
  const first = d.doing[0];
  if (first) return d.doing.length > 1 ? `在做 ${d.doing.length} 件 · ${first}` : `在做 · ${first}`;
  return ['空着', PATH_TEXT[d.path], d.battery === null ? '' : `${d.battery}%`].filter(Boolean).join(' · ');
}

export function formatAgo(seconds: number): string {
  if (seconds < 90) return `${Math.round(seconds)} 秒前`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} 分钟前`;
  if (seconds < 172800) return `${Math.round(seconds / 3600)} 小时前`;
  return `${Math.round(seconds / 86400)} 天前`;
}
