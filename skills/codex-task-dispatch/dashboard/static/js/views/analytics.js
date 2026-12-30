import { cancel, read, capabilities } from '../api.js';
import { $, el, button, statusText, progress, number, percent, sensitive, taskLink } from '../format.js';
import { changeCard } from './drawer.js';

const pageSize = 20;
let snapshot, analytics, offset = 0;
let filter = { action: '', key: '' };
let displayedPage;

function rate(n, total) {
  return percent(total ? n / total : null);
}

function recovery({ succeeded, attempted }) {
  return rate(succeeded, attempted) + ' (' + succeeded + '/' + attempted + ')';
}

function kpiCell(label, value, color, ...lines) {
  return el('div', 'kpi-cell',
    el('span', 'meta', label),
    el('strong', color, value),
    lines.map(line => el('span', 'kpi-sub', line)));
}

function spanText(seconds) {
  if (seconds == null || !Number.isFinite(seconds)) return '-';
  const safe = Math.max(0, Math.round(seconds));
  if (safe < 60) return safe + 's';
  const mins = Math.floor(safe / 60);
  const secs = safe % 60;
  if (mins < 60) return secs ? mins + 'm ' + ('0' + secs).slice(-2) + 's' : mins + 'm';
  const hours = Math.floor(mins / 60);
  const rem = mins % 60;
  return rem ? hours + 'h ' + ('0' + rem).slice(-2) + 'm' : hours + 'h';
}

function durationSection(data) {
  const dur = data.duration;
  const gapsRoot = $('#duration-gaps');
  const chRoot = $('#duration-channels');
  if (!dur) {
    if (gapsRoot) gapsRoot.replaceChildren(el('span', 'meta', '暂无执行耗时记录'));
    if (chRoot) chRoot.replaceChildren(el('span', 'meta', '暂无通道耗时记录'));
    return;
  }
  if (gapsRoot) {
    const rows = dur.top_wait_gaps || [];
    if (!rows.length) {
      gapsRoot.replaceChildren(el('span', 'meta', '暂无明显等待空隙'));
    } else {
      gapsRoot.replaceChildren(el('table', 'ranking-table',
        el('thead', '', el('tr', '', ['任务编号', '名称', '执行耗时', '总跨度', '等待空隙'].map(name => el('th', '', name)))),
        el('tbody', '', rows.map(item => el('tr', '',
          el('td', '', taskLink(item.编号)),
          el('td', '', item.名称),
          el('td', 'tone-accent', spanText(item.active_duration_sec)),
          el('td', 'meta', spanText(item.total_span_sec)),
          el('td', 'tone-warn', spanText(item.wait_gap_sec)))))));
    }
  }
  if (chRoot) {
    const { codex, agy, worker, audit } = dur.by_channel || {};
    const entries = [
      ['Codex 委托', codex],
      ['AGY 委托', agy],
      ['Worker 执行', worker],
      ['独立验收', audit],
    ].filter(([, stats]) => stats && stats.rounds > 0);
    if (!entries.length) {
      chRoot.replaceChildren(el('span', 'meta', '暂无通道耗时记录'));
    } else {
      const peak = Math.max(1, ...entries.map(([, stats]) => stats.total_active_sec));
      chRoot.replaceChildren(el('div', 'bar-list', entries.map(([label, stats]) =>
        el('div', 'bar-item',
          el('div', 'row wrap',
            el('strong', '', label),
            el('span', 'meta', number(stats.rounds) + ' 轮'),
            el('strong', 'push tone-accent', spanText(stats.total_active_sec))),
          progress(label + ' 执行耗时', stats.total_active_sec / peak, 'tone-accent'),
          el('div', 'row wrap meta',
            el('span', '', '轮均耗时 ' + spanText(stats.avg_sec)))))));
    }
  }
}

function summary({ token_totals: t, rework, anomalies: a, duration: dur }) {
  const d = rework.decision_counts;
  const passed = d.通过 || 0;
  const reviewed = passed + (d.阶段通过 || 0) + (d.退回 || 0);
  const errors = Object.values(a.by_type).reduce((sum, n) => sum + n, 0);
  const cells = [
    kpiCell('累计 Token 含缓存', number(t.total_with_cache), 'tone-accent',
      '有效计量 ' + number(t.rounds_with_usage) + ' / ' + number(t.total_rounds) + ' 轮',
      '缓存写入 ' + number(t.cache_creation_input_tokens)),
    kpiCell('缓存命中率', percent(t.cache_hit_rate), 'tone-ok',
      '缓存读取 ' + number(t.cache_read_input_tokens),
      '未缓存输入 ' + number(t.input_tokens) + ' · 输出 ' + number(t.output_tokens)),
    kpiCell('累计退回次数', number(rework.total_returns), rework.total_returns ? 'tone-warn' : '',
      '涉及 ' + number(rework.total_reworked_tasks) + ' 个任务 · 免验收 ' + number(d.免验收 || 0),
      '独验通过率 ' + rate(passed, reviewed) + ' (通过 / 已复核)'),
    kpiCell('异常总数', number(errors), errors ? 'tone-danger' : 'tone-ok',
      '配置异常 ' + number(a.config_anomalies) + ' · 自动恢复 ' + recovery(a.auto_recovery),
      '空正文补抽 ' + recovery(a.empty_extract)),
    ...(dur ? [kpiCell('累计执行耗时', spanText(dur.total_active_sec), 'tone-accent',
      '总跨度 ' + spanText(dur.total_span_sec) + ' · 活跃占比 ' + percent(dur.active_ratio),
      '均执行 ' + spanText(dur.avg_active_sec) + ' / 均跨度 ' + spanText(dur.avg_span_sec) + ' (' + number(dur.measured_tasks) + ' 任务)')] : []),
  ];
  $('#kpis').replaceChildren(...cells);
}

function usageChart() {
  if (!analytics) return;
  const groups = Object.entries(analytics[$('#group-by').value]);
  const max = Math.max(1, ...groups.map(([, g]) => g.total_with_cache));
  const root = $('#usage-bars');
  if (!groups.length) {
    root.replaceChildren(el('div', 'empty-state', '暂无用量数据'));
    return;
  }
  root.replaceChildren(el('div', 'bar-list', groups.map(([label, g]) => {
    const avg = g.avg_output_tokens == null ? '' : ' · 均值 ' + number(Math.round(g.avg_output_tokens));
    return el('div', 'bar-item',
      el('div', 'row wrap',
        el('strong', '', label),
        el('span', 'meta', number(g.rounds) + ' 轮'),
        el('strong', 'push', number(g.total_with_cache))),
      progress(label + ' 含缓存 Token', g.total_with_cache / max, 'tone-accent'),
      el('div', 'row wrap meta',
        el('span', '', '输出 ' + number(g.output_tokens) + avg),
        el('span', g.budget_warnings ? 'push tone-warn' : 'push', '预警 ' + g.budget_warnings + ' 次')));
  })));
}

function svgNode(tag, attrs) {
  const node = document.createElementNS($('.symbols').namespaceURI, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  return node;
}

function trendChart() {
  if (!analytics) return;
  const unit = $('#time-unit').value;
  const rows = analytics.timeline[unit].slice(-24);
  const root = $('#trend');
  if (!rows.length) {
    root.replaceChildren(el('div', 'empty-state', '暂无活动记录'));
    return;
  }
  const peak = Math.max(1, ...rows.flatMap(row => [row.dispatches, row.completed]));
  const plot = el('div', 'plot');
  for (const row of rows) {
    const label = row.time + (unit === 'hourly' ? ':00' : '') +
      ' · 派发轮次 ' + row.dispatches + ' · 完成任务 ' + row.completed;
    const bucket = el('div', 'bucket');
    bucket.title = label;
    bucket.setAttribute('aria-label', label);
    const chart = svgNode('svg', { viewBox: '0 0 100 100', preserveAspectRatio: 'none' });
    for (const [key, x, color] of [['dispatches', 8, 'tone-active'], ['completed', 54, 'tone-ok']]) {
      const height = 100 * row[key] / peak;
      chart.append(svgNode('rect', { x, y: 100 - height, width: 38, height, class: color }));
    }
    bucket.append(chart);
    plot.append(bucket);
  }
  const ticks = el('div', 'row');
  for (const index of new Set([0, rows.length - 1])) {
    ticks.append(el('time', index ? 'push' : '', rows[index].time + (unit === 'hourly' ? ':00' : '')));
  }
  root.replaceChildren(
    el('div', 'row wrap meta',
      statusText('派发轮次', { color: 'tone-active' }),
      statusText('完成任务', { color: 'tone-ok' }),
      el('span', 'push', '峰值 ' + number(peak))),
    plot, ticks);
}

function countBars(items, color) {
  const rows = Object.entries(items).sort((a, b) => b[1] - a[1]);
  if (!rows.length) return el('span', 'meta', '暂无记录');
  return el('div', 'count-list', rows.map(([key, n]) =>
    el('div', 'count-row',
      el('span', '', key),
      progress(key, n / rows[0][1], color),
      el('strong', '', number(n)))));
}

function recoveryBar(label, value) {
  return el('div', 'bar-item',
    el('div', 'row wrap', el('span', 'meta', label), el('strong', 'push', recovery(value))),
    progress(label, value.attempted ? value.succeeded / value.attempted : 0, 'tone-ok'));
}

function diagnostics(data) {
  const { rework: r, anomalies: a } = data;
  durationSection(data);
  const decisions = Object.entries(r.decision_counts);
  const table = el('table', 'ranking-table',
    el('thead', '', el('tr', '', ['任务编号', '名称', '退回次数'].map(name => el('th', '', name)))),
    el('tbody', '', r.top_reworked.map(t => el('tr', '',
      el('td', '', taskLink(t.编号)),
      el('td', '', t.名称),
      el('td', 'tone-warn', String(t.rework_count))))));

  $('#quality').replaceChildren(
    el('div', 'stack',
      el('span', 'sub-heading', '验收与复核分布'),
      decisions.length
        ? el('div', 'decision-ledger', decisions.map(([key, n]) =>
          el('span', 'row tight', statusText(key), el('strong', '', String(n)))))
        : el('span', 'meta', '暂无决定'),
      el('span', 'sub-heading', '高频退回任务'),
      r.top_reworked.length ? table : el('span', 'meta', '暂无退回记录'),
      el('span', 'sub-heading', '未解决问题标签'),
      r.unresolved_issue_counts.length
        ? el('div', 'row wrap', r.unresolved_issue_counts.map(({ issue, count }) =>
          el('span', 'meta tone-hold sensitive-text', issue + ' × ' + count)))
        : el('span', 'meta', '暂无未解决问题')));

  $('#anomalies').replaceChildren(
    el('div', 'stack',
      el('span', 'sub-heading', '异常类型分布'),
      countBars(a.by_type, 'tone-hold'),
      el('span', 'sub-heading', '预算预警触发项'),
      countBars(a.budget_warning_counts, 'tone-warn'),
      el('span', 'sub-heading', '断流与空正文恢复率'),
      recoveryBar('自动恢复', a.auto_recovery),
      recoveryBar('空正文补抽', a.empty_extract)));
}

function loadActivity(background = false) {
  const root = $('#activity-list');
  const params = new URLSearchParams({ limit: String(pageSize), offset: String(offset) });
  if (filter.key) params.set('key', filter.key);
  if (filter.action) params.set('action', filter.action);
  if (!background) {
    displayedPage = null;
    root.removeAttribute('data-error');
    root.textContent = '正在读取变更记录...';
    $('#activity-count').textContent = '';
    $('#activity-pages').replaceChildren();
  }
  return read('activity', '/api/changelog?' + params, data => {
    snapshot(data);
    root.removeAttribute('data-error');
    const pageContent = JSON.stringify([data.total, data.items.map(item =>
      [item.编号, item.时间, item.操作, item.diffs.length, item.diffs.slice(0, 3)])]);
    if (pageContent === displayedPage) return;
    displayedPage = pageContent;
    root.replaceChildren(...data.items.map(item => changeCard(item, true)));
    $('#activity-count').textContent = '共 ' + number(data.total) + ' 条';
    if (!data.items.length) root.append(el('div', 'empty-state', '没有匹配的变更记录'));
    const previous = button('上一页', 'text-btn');
    const next = button('下一页', 'text-btn');
    previous.disabled = !offset;
    next.disabled = !data.has_more;
    function page(delta) {
      offset += delta;
      loadActivity();
      $('#activity').scrollIntoView({ block: 'start' });
    }
    previous.addEventListener('click', () => page(-pageSize));
    next.addEventListener('click', () => page(pageSize));
    $('#activity-pages').replaceChildren(
      el('div', 'pager-nav', previous,
        el('span', 'meta', '第 ' + (offset / pageSize + 1) + ' / ' + Math.max(1, Math.ceil(data.total / pageSize)) + ' 页'),
        next));
  }, error => {
    if (!root.firstElementChild) root.textContent = '';
    root.dataset.error = error.message === '404' ? '找不到该任务编号' : '变更读取失败，请刷新重试';
  }, background);
}

function applyFilter() {
  const input = $('#change-key');
  const key = input.value.trim().toUpperCase();
  if (key && !/^[TS]-\d{3,}$/.test(key)) {
    input.setCustomValidity('请输入完整任务编号，例如 T-091 或 S-001');
    input.reportValidity();
    return;
  }
  filter = { key, action: $('#change-action').value };
  offset = 0;
  loadActivity();
}

export function initAnalytics(onSnapshot) {
  snapshot = onSnapshot;
  $('#group-by').addEventListener('change', usageChart);
  $('#time-unit').addEventListener('change', trendChart);
  $('#activity-filter').addEventListener('submit', event => {
    event.preventDefault();
    applyFilter();
  });
  $('#change-action').addEventListener('change', applyFilter);
  $('#change-key').addEventListener('input', event => {
    const input = event.target;
    input.setCustomValidity('');
    if (!input.value || /^[TS]-\d{3,}$/i.test(input.value.trim())) applyFilter();
  });
}

export function refreshAnalytics(background = false) {
  const insights = $('#insights');
  if(!capabilities.full){
    return read('analytics','/api/analytics',data=>{
      for(const section of insights.querySelectorAll('.analytics-split'))section.hidden=true;
      $('#activity').hidden=true;
      $('#kpis').replaceChildren(...data.groups.map(([label,entries])=>el('section','analytics-block',
        el('h2','',label),...entries.map(([v,n])=>el('div','snap-row',statusText(v),progress(v,n/data.total,'tone-active'),String(n))))));
    },()=>{insights.dataset.error='诊断读取失败'},background);
  }
  if (!analytics) $('#kpis').textContent = '正在读取用量...';
  return Promise.all([loadActivity(background), read('analytics', '/api/analytics', data => {
    snapshot(data);
    insights.removeAttribute('data-error');
    analytics = data;
    summary(data);
    usageChart();
    trendChart();
    diagnostics(data);
  }, () => {
    if(!capabilities.full){
    return read('analytics','/api/analytics',data=>{
      for(const section of insights.querySelectorAll('.analytics-split'))section.hidden=true;
      $('#activity').hidden=true;
      $('#kpis').replaceChildren(...data.groups.map(([label,entries])=>el('section','analytics-block',
        el('h2','',label),...entries.map(([v,n])=>el('div','snap-row',statusText(v),progress(v,n/data.total,'tone-active'),String(n))))));
    },()=>{insights.dataset.error='诊断读取失败'},background);
  }
  if (!analytics) $('#kpis').textContent = '';
    insights.dataset.error = '用量与诊断刷新失败，请重试';
  }, background)]);
}

export function cancelAnalytics() {
  cancel('analytics');
  cancel('activity');
  displayedPage = null;
}
