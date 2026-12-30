import { $, el, icon, button, statusText, taskStatus, taskLink, copyButton, sensitive, timestamp, progress, joinMeta } from '../format.js';

import { fetchPage, capabilities } from '../api.js';
const filters = [
  ['status', 'statuses', '状态'],
  ['acceptance', 'acceptances', '验收'],
  ['receipt', 'receipts', '回传'],
  ['project', 'projects', '所属项目'],
  ...(capabilities.full ? [['policy', 'policies', '验收策略']] : []),
];

const lanes = [
  ['进行中与已派发', 'tone-active', ['进行中', '已派发']],
  ['验收中', 'tone-audit', ['验收中']],
  ['待验收', 'tone-warn', ['待验收']],
  ['受阻与待核实', 'tone-danger', ['受阻', '已中断', '待核实']],
  ['待派发与取消中', 'tone-hold', ['待派发', '取消中']],
  ['监测服务', 'tone-ok', ['监测中']],
];

const closedStates = new Set(['已完成', '已取消', '已停用']);
const mobileQuery = window.matchMedia('(max-width: 680px)');
const layoutButton = $('#layout-switch');
const layoutRoot = document.documentElement;
let forcePhone = new URLSearchParams(location.search).get('layout') === 'mobile';
let latestCounts = null;

function isMobile() {
  return layoutRoot.hasAttribute('data-compact');
}

// A phone WebView can expose a much wider CSS viewport than its visible screen.
// Keep the screen hint local. Never inspect the host, parent document or account.
function updateLayout() {
  const { width, height } = window.screen;
  const shortSide = Math.min(width, height);
  const phone = (navigator.maxTouchPoints > 0 && shortSide > 0 && shortSide <= 540)
    || /iPhone|iPod|Android.*Mobile/i.test(navigator.userAgent);
  const compact = forcePhone || mobileQuery.matches || phone;
  const changed = compact !== isMobile();
  layoutRoot.toggleAttribute('data-compact', compact);
  if (compact && !mobileQuery.matches) {
    const limit = phone && width >= 320 && width <= 540 ? width
      : phone && width > height && shortSide <= 540 ? 680 : 430;
    layoutRoot.style.setProperty('--phone-limit', limit + 'px');
  } else {
    layoutRoot.style.removeProperty('--phone-limit');
  }
  if (layoutButton) layoutButton.hidden = compact && !forcePhone;
  if (layoutButton) layoutButton.textContent = forcePhone ? '恢复自动布局' : '手机布局';
  if (changed) window.dispatchEvent(new Event('board-layout'));
}

layoutButton?.addEventListener('click', () => {
  forcePhone = !forcePhone;
  const url = new URL(location.href);
  if (forcePhone) url.searchParams.set('layout', 'mobile');
  else url.searchParams.delete('layout');
  try { history.replaceState(history.state, '', url); } catch {}
  updateLayout();
});
mobileQuery.addEventListener('change', updateLayout);
window.addEventListener('resize', updateLayout);
window.addEventListener('pageshow', updateLayout);
updateLayout();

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

function durationTitle(r) {
  return joinMeta([
    r.active_duration_sec != null ? '执行耗时 ' + spanText(r.active_duration_sec) : null,
    r.total_span_sec != null ? '总跨度 ' + spanText(r.total_span_sec) : null,
    r.wait_gap_sec != null && r.wait_gap_sec > 0 ? '等待空隙 ' + spanText(r.wait_gap_sec) : null,
  ]);
}

function differsFromSpan(r) {
  return r.total_span_sec != null && r.wait_gap_sec != null
    && (r.wait_gap_sec >= 60 || (r.wait_gap_sec >= 15 && r.total_span_sec >= r.active_duration_sec * 2));
}

function durationBadge(r) {
  const title = durationTitle(r);
  if (r.active_duration_sec != null) {
    const node = el('span', 'duration-pair',
      el('span', 'tone-accent', '执行 ' + spanText(r.active_duration_sec)),
      differsFromSpan(r) ? el('span', 'meta', '· 跨度 ' + spanText(r.total_span_sec)) : null);
    if (title) node.title = title;
    return node;
  }
  if (r.total_span_sec != null) {
    const node = el('span', 'meta', '跨度 ' + spanText(r.total_span_sec));
    if (title) node.title = title;
    return node;
  }
  return null;
}

function durationCells(r) {
  const title = durationTitle(r);
  if (r.active_duration_sec != null) {
    const exec = el('span', 'cell-sub tone-accent', '执行 ' + spanText(r.active_duration_sec));
    if (title) exec.title = title;
    if (differsFromSpan(r)) {
      const span = el('span', 'cell-sub', '总跨度 ' + spanText(r.total_span_sec));
      if (title) span.title = title;
      return [exec, span];
    }
    return [exec];
  }
  if (r.total_span_sec != null) {
    const span = el('span', 'cell-sub', '总跨度 ' + spanText(r.total_span_sec));
    if (title) span.title = title;
    return [span];
  }
  return [];
}

function descriptionBlock(r) {
  const closed = closedStates.has(r.状态);
  const progressText = closed ? (r.结果 || r.进度) : r.进度;
  const progressPrefix = closed && r.结果 ? '结果 · ' : '进度 · ';
  const showProgress = progressText && progressText !== r.目标;
  return el('div', 'task-desc',
    r.目标 ? sensitive(r.目标, 'task-goal clamp') : null,
    showProgress ? sensitive(progressPrefix + progressText, 'task-progress clamp') : null,
    !closed && r.下一步 ? sensitive('下一步: ' + r.下一步, 'task-progress clamp') : null);
}

function taskItem(r, showReceipt = false) {
  const rightMeta = showReceipt
    ? joinMeta([r.回传, r.验收])
    : joinMeta([r.current_level, r.audit_policy ? '验收' + r.audit_policy : null]);
  const node = el('article', 'task-item',
    el('div', 'task-head',
      el('div', 'row tight', taskLink(r.编号), statusText(r.健康 || taskStatus(r), { live: r.has_running_job })),
      rightMeta && el('span', 'meta', rightMeta)),
    el('div', 'task-title clamp', r.名称),
    descriptionBlock(r),
    el('div', 'task-foot',
      r.is_project ? el('span', 'tone-accent', '主任务')
        : r.project_id ? taskLink(r.project_id, r.project_id, 'meta tone-accent')
          : r.coordination_for ? taskLink(r.coordination_for, '协调 ' + r.coordination_for, 'meta tone-warn') : null,
      timestamp(r.结束时间 || r.最近活动),
      durationBadge(r),
      el('span', '', r.round_count + (capabilities.full ? ' 轮' : ' 次派发')),
      r.rework_count > 0 ? el('span', 'tone-danger', '退回 ' + r.rework_count) : null,
      r.pending_notice ? el('span', 'tone-warn', '待处理 ' + r.pending_notice) : null,
      r.回传 === '回传失败' ? el('span', 'tone-danger', '回传失败') : null,
      copyButton(r.cli_commands.brief_full, undefined, '复制 ' + r.cli_commands.brief_full)));
  node.dataset.task = r.编号;
  return node;
}

function createLedger(cfg) {
  const state = {
    query: { ...cfg.defaults },
    mode: isMobile() && (!capabilities.full || forcePhone) ? 'table' : cfg.defaultMode,
    desktopMode: cfg.defaultMode,
    phoneMode: capabilities.full && !forcePhone ? cfg.defaultMode : 'table',
    mobileLane: 'all',
    collapsed: new Set(),
    expandedArchived: new Set(),
    archivedChildren: new Map(),
    loadingArchived: new Set(),
    data: null,
    reload: null,
    searchTimer: null,
  };

  function includeServices() {
    if (!cfg.includeSel) return false;
    return Boolean($(cfg.includeSel)?.checked);
  }

  function syncInclude(checked) {
    if (!cfg.includeSel) return;
    const box = $(cfg.includeSel);
    if (box) box.checked = checked;
    const mobileBox = cfg.includeMobileSel ? $(cfg.includeMobileSel) : null;
    if (mobileBox) mobileBox.checked = checked;
  }

  function syncModeButtons() {
    const modesEl = $(cfg.modesSel);
    if (!modesEl) return;
    const colsBtn = modesEl.querySelector('[data-mode="columns"]');
    if (colsBtn) colsBtn.hidden = state.query.scope !== 'active';
    if (state.query.scope !== 'active' && state.mode === 'columns') state.mode = cfg.defaultMode;
    if (isMobile() && state.mode === 'columns') state.mode = cfg.defaultMode;
    for (const item of modesEl.children) {
      item.setAttribute('aria-pressed', String(item.dataset.mode === state.mode));
    }
  }

  function updateFilterBadge() {
    const badge = $(cfg.filterBadgeSel);
    if (!badge) return;
    let activeCount = 0;
    for (const [key] of filters) {
      if (state.query[key]) activeCount += 1;
    }
    if (state.query.sort !== cfg.defaults.sort || state.query.order !== cfg.defaults.order) activeCount += 1;
    if (state.query.scope === 'active' && includeServices()) activeCount += 1;
    badge.textContent = activeCount ? '(' + activeCount + ')' : '';
  }

  function updateSummary() {
    const node = $(cfg.summarySel);
    if (!node) return;
    if (cfg.kind === 'archive') {
      const total = state.data ? state.data.total : latestCounts?.closed;
      const baseSortLabel = {
        end: '按结束时间',
        recent: '按最近活动',
        id: '按任务编号',
        start: '按开始时间',
        rounds: '按累计轮次',
        rework: '按退回次数',
      }[state.query.sort] || '按结束时间';
      const sortLabel = state.query.sort === 'active_duration' ? '按执行耗时'
        : state.query.sort === 'total_span' ? '按总跨度' : baseSortLabel;
      const dirLabel = state.query.order === 'desc' ? '倒序' : '升序';
      node.textContent = total == null ? '已完成、已取消与已停用记录' : '共 ' + total + ' 项 · ' + sortLabel + dirLabel;
    } else {
      const total = state.data ? state.data.total : null;
      const scopeLabel = state.query.scope === 'active'
        ? (includeServices() ? '活跃任务与监测服务' : '活跃任务')
        : '全部任务';
      node.textContent = total == null ? scopeLabel : scopeLabel + ' · 共 ' + total + ' 项';
    }
  }

  function path() {
    const params = new URLSearchParams(state.query);
    if (state.query.scope === 'active' && includeServices()) params.set('include_services', '1');
    return '/api/tasks?' + params;
  }

  function update(changes = {}) {
    Object.assign(state.query, { page: 1 }, changes);
    state.data = null;
    $(cfg.pagesSel).replaceChildren();
    $(cfg.resultsSel).replaceChildren();
    if (cfg.scopesSel) {
      for (const b of $(cfg.scopesSel).children) {
        b.setAttribute('aria-pressed', String(b.dataset.scope === state.query.scope));
      }
      if (cfg.withServicesSel) $(cfg.withServicesSel).hidden = state.query.scope !== 'active';
      if (cfg.withServicesMobileSel) $(cfg.withServicesMobileSel).hidden = state.query.scope !== 'active';
    }
    syncModeButtons();
    $(cfg.orderSel).textContent = state.query.order === 'desc' ? '降序 ↓' : '升序 ↑';
    updateFilterBadge();
    if (latestCounts) applyCounts(latestCounts);
    if (state.reload) state.reload();
  }

  function fillFilters(facets) {
    for (const [key, field, label] of filters) {
      const select = $('#' + cfg.filterPrefix + key);
      if (!select) continue;
      const options = facets[field].map(value => key === 'project'
        ? new Option(value.编号 + ' ' + value.名称, value.编号) : new Option(value, value));
      const selected = state.query[key] || '';
      if (selected && !options.some(option => option.value === selected)) options.push(new Option(selected, selected));
      select.replaceChildren(new Option('全部' + label, ''), ...options);
      select.value = selected;
    }
  }

  async function toggleArchivedChildren(projectId) {
    if (state.expandedArchived.has(projectId)) {
      state.expandedArchived.delete(projectId);
      if (state.data) drawResults();
      return;
    }
    state.expandedArchived.add(projectId);
    if (!state.archivedChildren.has(projectId) && !state.loadingArchived.has(projectId)) {
      state.loadingArchived.add(projectId);
      if (state.data) drawResults();
      try {
        const params = new URLSearchParams({
          scope: 'archived',
          project: projectId,
          sort: 'id',
          order: 'asc',
          page_size: '200',
        });
        const response = await fetchPage('/api/tasks?' + params);
        if (response.ok) {
          const result = await response.json();
          state.archivedChildren.set(projectId, result.items || []);
        }
      } catch {
        state.archivedChildren.set(projectId, []);
      } finally {
        state.loadingArchived.delete(projectId);
        if (state.data) drawResults();
      }
    } else if (state.data) {
      drawResults();
    }
  }

  function treeChildNode(r, isArchivedExtra = false) {
    const closed = closedStates.has(r.状态);
    const roleTag = r.is_final_audit ? '终验' : r.plan_group;
    const rightMeta = closed
      ? joinMeta([r.回传, r.验收])
      : joinMeta([r.current_level, r.audit_policy ? '验收' + r.audit_policy : null]);
    const node = el('article', closed || isArchivedExtra ? 'tree-child closed' : 'tree-child',
      el('div', 'tree-node-top',
        el('div', 'row wrap tight',
          taskLink(r.编号),
          statusText(r.健康 || taskStatus(r), { live: r.has_running_job }),
          roleTag ? el('span', r.is_final_audit ? 'meta tone-warn' : r.plan_group === '协调单' ? 'meta tone-hold' : 'meta', roleTag) : null),
        rightMeta ? el('span', 'meta', rightMeta) : null),
      el('div', 'task-title', r.名称),
      descriptionBlock(r),
      el('div', 'task-foot',
        timestamp(r.结束时间 || r.最近活动),
        durationBadge(r),
        el('span', '', r.round_count + (capabilities.full ? ' 轮' : ' 次派发')),
        r.rework_count > 0 ? el('span', 'tone-danger', '退回 ' + r.rework_count) : null,
        r.pending_notice ? el('span', 'tone-warn', '待处理 ' + r.pending_notice) : null,
        r.回传 === '回传失败' ? el('span', 'tone-danger', '回传失败') : null,
        copyButton(r.cli_commands.brief_full, undefined, '复制 ' + r.cli_commands.brief_full)));
    node.dataset.task = r.编号;
    return node;
  }

  function treeBranch(projectId, parentRow, projectLabel, children) {
    const isCollapsed = state.collapsed.has(projectId);
    const c = parentRow?.child_counts;
    const toggle = button(icon('chevron'), isCollapsed ? 'tree-toggle collapsed' : 'tree-toggle', isCollapsed ? '展开子任务' : '收起子任务');
    toggle.setAttribute('aria-expanded', String(!isCollapsed));
    toggle.addEventListener('click', e => {
      e.stopPropagation();
      if (state.collapsed.has(projectId)) state.collapsed.delete(projectId);
      else state.collapsed.add(projectId);
      drawResults();
    });

    const rollupParts = [];
    if (c) {
      if (c.plan_total) rollupParts.push('原计划 ' + c.plan_done + '/' + c.plan_total);
      rollupParts.push(c.active + ' 活跃 / ' + c.total + ' 子任务');
      if (c.blocked) rollupParts.push(c.blocked + ' 受阻');
    } else {
      rollupParts.push('匹配 ' + children.length + ' 个子任务');
    }

    let head;
    if (parentRow) {
      const ratio = c && c.total ? c.done / c.total : null;
      head = el('article', 'tree-parent',
        el('div', 'tree-parent-bar',
          toggle,
          el('div', 'tree-parent-main',
            el('div', 'tree-node-top',
              el('div', 'row wrap tight',
                taskLink(parentRow.编号),
                statusText(taskStatus(parentRow), { live: parentRow.has_running_job }),
                el('span', 'meta tone-accent', '主任务')),
              el('span', 'meta', rollupParts.join(' · '))),
            el('div', 'tree-parent-title', parentRow.名称),
            descriptionBlock(parentRow),
            ratio != null ? el('div', 'tree-progress', progress(parentRow.名称 + ' 完成度', ratio, 'tone-ok')) : null,
            el('div', 'task-foot',
              timestamp(parentRow.结束时间 || parentRow.最近活动),
              durationBadge(parentRow),
              el('span', '', parentRow.round_count + ' 轮'),
              parentRow.pending_notice ? el('span', 'tone-warn', '待处理 ' + parentRow.pending_notice) : null,
              copyButton(parentRow.cli_commands.brief_full, undefined, '复制 ' + parentRow.cli_commands.brief_full)))));
      head.dataset.task = parentRow.编号;
    } else {
      head = el('article', 'tree-parent ghost',
        el('div', 'tree-parent-bar',
          toggle,
          el('div', 'tree-parent-main',
            el('div', 'tree-node-top',
              el('div', 'row wrap tight',
                taskLink(projectId),
                el('span', 'meta tone-accent', '所属主任务')),
              el('span', 'meta', rollupParts.join(' · '))),
            el('div', 'tree-parent-title', projectLabel || projectId))));
      head.dataset.task = projectId;
    }

    const branch = el('section', 'tree-group', head);
    if (!isCollapsed) {
      const childList = el('div', 'tree-children');
      if (children.length) {
        for (const child of children) childList.append(treeChildNode(child));
      } else if (!c?.closed) {
        childList.append(el('div', 'tree-empty', '当前筛选下无匹配子任务'));
      }

      if (state.query.scope === 'active' && c?.closed > 0 && !state.query.q && !state.query.status) {
        const showingArchived = state.expandedArchived.has(projectId);
        const isLoading = state.loadingArchived.has(projectId);
        const moreBtn = button(
          isLoading
            ? '正在加载已归档子任务...'
            : showingArchived
              ? '收起已归档子任务 (' + c.closed + ')'
              : '展开其余 ' + c.closed + ' 个已归档子任务',
          'tree-archived-btn',
        );
        moreBtn.disabled = isLoading;
        moreBtn.addEventListener('click', e => {
          e.stopPropagation();
          toggleArchivedChildren(projectId);
        });
        childList.append(moreBtn);
        if (showingArchived && !isLoading) {
          const existing = new Set(children.map(item => item.编号));
          const extra = (state.archivedChildren.get(projectId) || []).filter(item => !existing.has(item.编号));
          for (const item of extra) childList.append(treeChildNode(item, true));
        }
      }
      branch.append(childList);
    }
    return branch;
  }

  function tree(items) {
    const byId = new Map(items.map(r => [r.编号, r]));
    const projectNames = new Map((state.data.facets.projects || []).map(p => [p.编号, p.名称]));
    const branches = new Map();
    const standalone = [];

    for (const r of items) {
      if (r.is_project) {
        if (!branches.has(r.编号)) branches.set(r.编号, { parent: r, children: [] });
        else branches.get(r.编号).parent = r;
      }
    }

    for (const r of items) {
      if (r.is_project) continue;
      const owner = r.project_id || r.coordination_for;
      if (owner && (branches.has(owner) || projectNames.has(owner) || byId.has(owner))) {
        if (!branches.has(owner)) branches.set(owner, { parent: byId.get(owner) || null, children: [] });
        branches.get(owner).children.push(r);
      } else {
        standalone.push(r);
      }
    }

    const root = el('div', 'tree-list');
    for (const [projectId, group] of branches) {
      group.children.sort((a, b) => {
        const rank = item => (item.plan_group === '原计划' ? 0 : item.plan_group === '追加' ? 1 : 2);
        return rank(a) - rank(b) || a.编号.localeCompare(b.编号, undefined, { numeric: true });
      });
      root.append(treeBranch(projectId, group.parent, projectNames.get(projectId), group.children));
    }

    if (standalone.length) {
      root.append(el('section', 'tree-standalone',
        el('div', 'tree-standalone-head',
          el('h3', '', branches.size ? '独立任务' : (cfg.kind === 'archive' ? '已归档独立任务' : '任务列表')),
          el('span', 'meta', String(standalone.length))),
        el('div', 'tree-standalone-list', standalone.map(r => taskItem(r, state.query.scope !== 'active')))));
    }
    return root;
  }

  function columns(items) {
    const grid = el('div', 'lanes');
    for (const [title, toneClass, states] of lanes) {
      const rows = items.filter(r => states.includes(taskStatus(r)));
      if (!rows.length && states.includes('监测中')) continue;
      grid.append(el('section', 'lane ' + toneClass,
        el('div', 'lane-head', el('h3', '', title), el('span', 'lane-count', String(rows.length))),
        rows.length ? el('div', 'lane-list', rows.map(r => taskItem(r))) : el('div', 'empty-state', '暂无任务')));
    }
    return grid;
  }

  function mobileList(items, isActiveScope) {
    const wrap = el('div', 'mobile-board');
    let filtered = items;
    if (isActiveScope) {
      const groups = [['all', '全部', items]];
      for (const [title, , states] of lanes) {
        const rows = items.filter(r => states.includes(taskStatus(r)));
        if (!rows.length && states.includes('监测中')) continue;
        groups.push([title, title, rows]);
      }
      if (!groups.some(([id]) => id === state.mobileLane)) state.mobileLane = 'all';
      const strip = el('div', 'lane-strip', groups.map(([id, label, rows]) => {
        const btn = button([label, el('span', 'seg-count', String(rows.length))], 'lane-pill');
        btn.setAttribute('aria-pressed', String(state.mobileLane === id));
        btn.addEventListener('click', () => {
          state.mobileLane = id;
          drawResults();
        });
        return btn;
      }));
      wrap.append(strip);
      const activeGroup = groups.find(([id]) => id === state.mobileLane);
      filtered = activeGroup ? activeGroup[2] : items;
    }
    wrap.append(filtered.length
      ? el('div', 'mobile-card-list', filtered.map(r => taskItem(r, !isActiveScope)))
      : el('div', 'empty-state', '当前分组暂无任务'));
    return wrap;
  }

  function table(items) {
    const isArchive = cfg.kind === 'archive';
    const headings = isArchive
      ? ['编号', '任务与目标', '状态', '结束与耗时', '回传与验收', capabilities.full?'轮次与退回':'派发次数', '结果摘要', '操作']
      : ['编号', '任务与目标', '状态', '回传与验收', capabilities.full?'轮次与退回':'派发次数', '活动与耗时', '进展与下一步', '操作'];
    const body = el('tbody');
    for (const r of items) {
      const closed = closedStates.has(r.状态);
      const progressText = closed ? (r.结果 || r.进度) : r.进度;
      const cells = isArchive
        ? [
            el('td', '', taskLink(r.编号)),
            el('td', '',
              el('div', 'task-title clamp', r.名称),
              r.目标 ? sensitive(r.目标, 'cell-sub clamp') : null,
              r.is_project ? el('span', 'cell-sub tone-accent', '主任务')
                : r.project_id ? el('span', 'cell-sub', taskLink(r.project_id, '属于 ' + r.project_id, 'meta tone-accent')) : null),
            el('td', '', statusText(r.状态)),
            el('td', '',
              timestamp(r.结束时间 || r.归档时间 || r.最近活动),
              ...durationCells(r),
              r.归档时间 && r.归档时间 !== r.结束时间 ? el('span', 'cell-sub', '归档 ' + r.归档时间.replace(/^\d{4}-/, '')) : null),
            el('td', '',
              el('div', '', r.回传),
              el('span', 'cell-sub', statusText(r.验收))),
            el('td', '',
              el('div', '', r.round_count + (capabilities.full ? ' 轮' : ' 次派发')),
              r.rework_count > 0 ? el('span', 'cell-sub tone-danger', '退回 ' + r.rework_count) : null),
            el('td', '', progressText ? sensitive(progressText, 'cell-sub clamp') : el('span', 'meta', '-')),
            el('td', '', el('div', 'row tight',
              taskLink(r.编号, '详情', 'text-btn accent'),
              copyButton(r.cli_commands.brief_full, undefined, '复制 ' + r.cli_commands.brief_full))),
          ]
        : [
            el('td', '', taskLink(r.编号)),
            el('td', '',
              el('div', 'task-title clamp', r.名称),
              r.目标 ? sensitive(r.目标, 'cell-sub clamp') : null,
              r.is_project ? el('span', 'cell-sub tone-accent', '主任务')
                : r.project_id ? el('span', 'cell-sub', taskLink(r.project_id, '属于 ' + r.project_id, 'meta tone-accent')) : null),
            el('td', '',
              statusText(taskStatus(r), { live: r.has_running_job }),
              r.健康 ? el('span', 'cell-sub', statusText(r.健康)) : null,
              r.pending_notice ? el('span', 'cell-sub tone-warn', r.pending_notice) : null),
            el('td', '',
              el('div', '', r.回传),
              el('span', 'cell-sub', statusText(r.验收))),
            el('td', '',
              el('div', '', r.round_count + (capabilities.full ? ' 轮' : ' 次派发')),
              r.rework_count > 0 ? el('span', 'cell-sub tone-danger', '退回 ' + r.rework_count) : null),
            el('td', '',
              timestamp(r.最近活动),
              ...durationCells(r),
              r.结束时间 ? el('span', 'cell-sub', timestamp(r.结束时间)) : null),
            el('td', '',
              progressText ? sensitive(progressText, 'cell-sub clamp') : el('span', 'meta', '-'),
              !closed && r.下一步 ? sensitive('下一步: ' + r.下一步, 'cell-sub clamp') : null),
            el('td', '', el('div', 'row tight',
              taskLink(r.编号, '详情', 'text-btn accent'),
              copyButton(r.cli_commands.brief_full, undefined, '复制 ' + r.cli_commands.brief_full))),
          ];
      const row = el('tr', 'clickable', ...cells);
      row.dataset.task = r.编号;
      body.append(row);
    }
    return el('div', 'table-wrap',
      el('table', '', el('thead', '', el('tr', '', headings.map(label => el('th', '', label)))), body));
  }

  function pagination({ page, total_pages, total, page_size }) {
    const last = Math.max(1, total_pages);
    function jump(label, target, disabled) {
      const b = button(label, 'text-btn');
      b.disabled = disabled;
      b.addEventListener('click', () => {
        update({ page: target });
        $(cfg.sectionSel).scrollIntoView({ block: 'start' });
      });
      return b;
    }
    const size = el('select', '', [20, 50, 100].map(n => new Option('每页 ' + n + ' 条', String(n))));
    size.setAttribute('aria-label', '每页条数');
    size.value = String(page_size);
    size.addEventListener('change', () => update({ page_size: Number(size.value) }));
    $(cfg.pagesSel).replaceChildren(
      el('span', '', '共 ' + total + ' 条'),
      size,
      el('div', 'pager-nav',
        jump('首页', 1, page === 1),
        jump('上一页', page - 1, page === 1),
        el('span', 'meta', page + ' / ' + last),
        jump('下一页', page + 1, page === last),
        jump('末页', last, page === last)));
  }

  function drawResults() {
    const root = $(cfg.resultsSel);
    const old = root.firstElementChild;
    const top = old?.scrollTop;
    const left = old?.scrollLeft;
    let view;
    if (!state.data.items.length) {
      view = el('div', 'empty-state', '没有符合筛选条件的任务');
    } else if (state.mode === 'tree') {
      view = tree(state.data.items);
    } else if (isMobile()) {
      view = mobileList(state.data.items, state.query.scope === 'active');
    } else {
      view = (state.query.scope === 'active' && state.mode === 'columns' ? columns : table)(state.data.items);
    }
    root.replaceChildren(view);
    if (old?.className === view.className) {
      view.scrollLeft = left;
      view.scrollTop = top;
    }
  }

  function init(fetchTasks) {
    if(!capabilities.full){
      $(cfg.sortSel).querySelector('[value="rework"]')?.remove();
      $(cfg.sortSel).querySelector('[value="active_duration"]')?.remove();
      $(cfg.sortSel).querySelector('[value="total_span"]')?.remove();
      $(cfg.sortSel).querySelector('[value="rounds"]').textContent='按派发次数';
    }
    state.reload = fetchTasks;
    const facetsEl = $(cfg.facetsSel);
    for (const [key, , label] of filters) {
      const select = el('select', '', new Option('全部' + label, ''));
      select.id = cfg.filterPrefix + key;
      select.setAttribute('aria-label', label);
      select.addEventListener('change', () => update({ [key]: select.value }));
      facetsEl.append(select);
    }
    if (cfg.scopesSel) {
      for (const b of $(cfg.scopesSel).children) {
        b.addEventListener('click', () => {
          state.mobileLane = 'all';
          update({ scope: b.dataset.scope });
        });
      }
    }
    for (const b of $(cfg.modesSel).children) {
      b.addEventListener('click', () => {
        state.mode = b.dataset.mode;
        syncModeButtons();
        if (state.data) drawResults();
      });
    }
    if (cfg.includeSel) {
      $(cfg.includeSel).addEventListener('change', () => {
        syncInclude($(cfg.includeSel).checked);
        update();
      });
    }
    if (cfg.includeMobileSel) {
      const mobileBox = $(cfg.includeMobileSel);
      if (mobileBox) {
        mobileBox.addEventListener('change', () => {
          syncInclude(mobileBox.checked);
          update();
        });
      }
    }
    const filterToggle = $(cfg.filterToggleSel);
    if (filterToggle) {
      filterToggle.addEventListener('click', () => {
        const panel = $(cfg.filterPanelSel);
        const open = panel.classList.toggle('filters-open');
        filterToggle.setAttribute('aria-expanded', String(open));
      });
    }
    $(cfg.querySel).addEventListener('input', () => {
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(() => update({ q: $(cfg.querySel).value.trim() }), 280);
    });
    $(cfg.sortSel).addEventListener('change', e => update({ sort: e.target.value }));
    $(cfg.orderSel).addEventListener('click', () => update({ order: state.query.order === 'desc' ? 'asc' : 'desc' }));
    $(cfg.resetSel).addEventListener('click', () => {
      clearTimeout(state.searchTimer);
      state.mobileLane = 'all';
      state.query = { ...cfg.defaults, scope: state.query.scope, page_size: state.query.page_size };
      $(cfg.querySel).value = '';
      syncInclude(false);
      $(cfg.sortSel).value = state.query.sort;
      for (const select of $(cfg.facetsSel).children) select.value = '';
      update();
    });
    window.addEventListener('board-layout', () => {
      if (isMobile()) {
        state.desktopMode = state.mode;
        state.mode = forcePhone ? 'table' : state.phoneMode;
      } else {
        state.phoneMode = state.mode;
        state.mode = state.desktopMode;
      }
      syncModeButtons();
      if (state.data) drawResults();
    });
    syncModeButtons();
    updateFilterBadge();
    updateSummary();
  }

  function render(next) {
    if (next.page > Math.max(next.total_pages, 1)) {
      update({ page: Math.max(1, next.total_pages) });
      return;
    }
    state.data = next;
    state.archivedChildren.clear();
    syncModeButtons();
    fillFilters(state.data.facets);
    updateSummary();
    drawResults();
    pagination(state.data);
  }

  return { init, render, path, includeServices, updateSummary };
}

const boardLedger = createLedger({
  kind: 'board',
  sectionSel: '#board',
  summarySel: '#board-summary',
  scopesSel: '#scopes',
  modesSel: '#modes',
  includeSel: '#include',
  includeMobileSel: '#include-mobile',
  withServicesSel: '#with-services',
  withServicesMobileSel: '#with-services-mobile',
  querySel: '#query',
  filterToggleSel: '#filter-toggle',
  filterPanelSel: '#filter-panel',
  filterBadgeSel: '#filter-badge',
  facetsSel: '#facets',
  filterPrefix: 'filter-',
  sortSel: '#sort',
  orderSel: '#order',
  resetSel: '#reset',
  resultsSel: '#results',
  pagesSel: '#pages',
  defaultMode: 'tree',
  defaults: { scope: 'active', sort: 'recent', order: 'desc', page: 1, page_size: 50 },
});

const archiveLedger = createLedger({
  kind: 'archive',
  sectionSel: '#archive',
  summarySel: '#archive-summary',
  scopesSel: null,
  modesSel: '#archive-modes',
  includeSel: null,
  includeMobileSel: null,
  withServicesSel: null,
  withServicesMobileSel: null,
  querySel: '#archive-query',
  filterToggleSel: '#archive-filter-toggle',
  filterPanelSel: '#archive-filter-panel',
  filterBadgeSel: '#archive-filter-badge',
  facetsSel: '#archive-facets',
  filterPrefix: 'archive-filter-',
  sortSel: '#archive-sort',
  orderSel: '#archive-order',
  resetSel: '#archive-reset',
  resultsSel: '#archive-results',
  pagesSel: '#archive-pages',
  defaultMode: 'table',
  defaults: { scope: 'archived', sort: 'end', order: 'desc', page: 1, page_size: 50 },
});

function applyCounts(counts) {
  const active = boardLedger.includeServices() ? counts.total - counts.closed : counts.active;
  for (const b of $('#scopes').children) {
    const num = { active, all: counts.total }[b.dataset.scope];
    if (num != null) b.querySelector('.seg-count').textContent = String(num);
  }
  const navBoard = $('#nav-board-count');
  if (navBoard) navBoard.textContent = String(active);
  const navArchive = $('#nav-archive-count');
  if (navArchive) navArchive.textContent = String(counts.closed);
  boardLedger.updateSummary();
  archiveLedger.updateSummary();
}

export function setCounts(next) {
  latestCounts = next;
  applyCounts(next);
}

export function tasksPath(kind = 'board') {
  return (kind === 'archive' ? archiveLedger : boardLedger).path();
}

export function initBoard(fetchBoard, fetchArchive) {
  boardLedger.init(fetchBoard);
  archiveLedger.init(fetchArchive);
}

export function renderBoard(next) {
  boardLedger.render(next);
}

export function renderArchive(next) {
  archiveLedger.render(next);
}
