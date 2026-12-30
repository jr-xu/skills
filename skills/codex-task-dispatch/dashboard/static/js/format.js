// 纯 DOM 构建与语义状态映射，不解析任何 HTML 字符串。
export const $ = selector => document.querySelector(selector);

export function el(tag, classes, ...children) {
  const node = document.createElement(tag);
  if (classes) node.className = classes;
  node.append(...children.flat().filter(value => value != null && value !== false));
  return node;
}

export function icon(name) {
  const ns = $('.symbols').namespaceURI;
  const svg = document.createElementNS(ns, 'svg');
  const use = document.createElementNS(ns, 'use');
  use.setAttribute('href', '#' + name);
  svg.setAttribute('aria-hidden', 'true');
  svg.append(use);
  return svg;
}

export function button(label, classes, title) {
  const node = el('button', classes, label);
  node.type = 'button';
  if (title) {
    node.title = title;
    node.setAttribute('aria-label', title);
  }
  return node;
}

export function taskLink(key, label = key, classes = 'key-link') {
  const node = button(label, classes);
  node.dataset.task = key;
  return node;
}

export function copyButton(value, label = icon('copy'), title = '复制命令') {
  const node = button(label, 'copy-btn', title);
  node.dataset.copy = value;
  return node;
}

const tones = new Map([
  ['tone-active', '进行中 运行中 busy 监测中 已派发 已发送'],
  ['tone-audit', '验收中'],
  ['tone-warn', '待验收 待派发 待回传 延迟'],
  ['tone-ok', '已完成 通过 在线 idle 已收到 已领取 已入队 阶段通过'],
  ['tone-danger', '受阻 需检查 回传失败 退回 陈旧心跳'],
  ['tone-hold', '取消中 待核实 已中断 投递待核'],
].flatMap(([cls, words]) => words.split(' ').map(word => [word, cls])));

export const tone = label => tones.get(label) || 'tone-muted';

export function taskStatus(r) {
  if (!r) return '';
  if (r.display_status) return r.display_status;
  if (r.状态 === '进行中' && (r.current_role === 'audit' || r.角色 === 'audit')) return '验收中';
  return r.状态 || '';
}

export function statusText(label, { live = false, color } = {}) {
  const cls = color || tone(label);
  return el('span', 'status-inline ' + cls, el('i', live ? 'dot dot-live' : 'dot'), label || '未知');
}

export const sensitive = (value, classes = '') =>
  el('span', classes ? 'sensitive-text ' + classes : 'sensitive-text', value || '无');

export const number = value => value == null ? '-' : value.toLocaleString('en-US');
export const percent = value => value == null ? '-' : (value * 100).toFixed(1) + '%';

export function timestamp(value) {
  const time = el('time', '', value ? value.replace(/^\d{4}-/, '') : '-');
  if (value) time.title = value;
  return time;
}

export function duration(seconds) {
  if (seconds == null) return '-';
  const safe = Math.max(0, Math.floor(seconds));
  return [Math.floor(safe / 3600), Math.floor(safe / 60) % 60, safe % 60]
    .map(n => String(n).padStart(2, '0')).join(':');
}

export function progress(label, ratio, colorClass) {
  const bar = el('progress', colorClass);
  bar.setAttribute('aria-label', label);
  bar.value = Math.max(0, Math.min(1, ratio ?? 0));
  return bar;
}

export function joinMeta(parts) {
  return parts.filter(Boolean).join(' · ');
}
