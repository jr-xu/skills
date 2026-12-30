import { $, el, button, statusText, taskStatus, tone, taskLink, progress, sensitive, timestamp, joinMeta } from '../format.js';
import { actorRow } from './header.js';

let selected = '';
let scope = 'active';
const closed = new Set(['已完成', '已取消', '已停用']);
const options = new Map();

function svgNode(tag, attrs) {
  const node = document.createElementNS($('.symbols').namespaceURI, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
  return node;
}

function completionCell(label, tasks, summary) {
  const done = tasks.filter(t => t.状态 === '已完成').length;
  return el('div', 'metric-cell',
    el('span', 'meta', label),
    el('strong', '', summary ?? (done + ' / ' + tasks.length)),
    progress(label, tasks.length ? done / tasks.length : 0, 'tone-ok'));
}

function gateStrip(final) {
  if (!final) return el('div', 'gate-strip', el('strong', '', '终验门禁'), el('span', 'meta', '尚未登记终验任务'));
  const later = final.later_deliveries;
  const row = el('div', later.length ? 'gate-strip warning' : 'gate-strip',
    el('strong', '', '终验门禁'),
    taskLink(final.编号),
    el('span', '', final.名称),
    statusText(taskStatus(final)),
    el('span', final.passed ? 'tone-ok' : 'tone-warn', final.passed ? '本轮已通过' : '尚未通过'));
  if (later.length) {
    row.append(el('strong', 'tone-danger', '终验后存在新增交付，需重新终验:'), ...later.map(k => taskLink(k)));
  }
  return row;
}

function distribution(project) {
  const allTasks = [...project.plan_tasks, ...project.extra_tasks];
  const counts = {};
  if (allTasks.length) {
    for (const task of allTasks) {
      const label = taskStatus(task);
      counts[label] = (counts[label] || 0) + 1;
    }
  } else if (project.子任务状态) {
    Object.assign(counts, project.子任务状态);
  }
  const entries = Object.entries(counts);
  const total = entries.reduce((sum, [, n]) => sum + n, 0) || 1;
  const legend = el('div', 'dist-legend', entries.map(([status, n]) =>
    el('span', 'row tight', statusText(status), el('strong', '', String(n)))));
  const bar = svgNode('svg', { class: 'dist-bar', viewBox: '0 0 1000 6', preserveAspectRatio: 'none', 'aria-label': '子任务状态分布' });
  let x = 0;
  for (const [status, n] of entries) {
    const w = (1000 * n) / total;
    bar.append(svgNode('rect', { x, y: 0, width: w, height: 6, class: tone(status) }));
    x += w;
  }
  return el('div', 'dist-block', legend, bar);
}

function matrix(project) {
  const id = project.project_id;
  if (!options.has(id)) options.set(id, { extra: !project.plan_tasks.length, openOnly: false });
  const state = options.get(id);
  const plan = button('原计划 ' + project.plan_tasks.length);
  const extra = button('追加 ' + project.extra_tasks.length);
  const check = el('input');
  check.type = 'checkbox';
  check.checked = state.openOnly;
  const grid = el('div', 'matrix-grid');

  function draw() {
    plan.setAttribute('aria-pressed', String(!state.extra));
    extra.setAttribute('aria-pressed', String(state.extra));
    const tasks = state.extra ? project.extra_tasks : project.plan_tasks;
    const shown = tasks.filter(t => !state.openOnly || !closed.has(t.状态));
    grid.replaceChildren(...shown.map(t => taskLink(t.编号, [
      el('span', 'row wrap tight',
        el('strong', 'tone-accent', t.编号),
        statusText(taskStatus(t), { live: t.has_running_job }),
        t.is_final_audit ? el('span', 'meta tone-warn', '终验') : null),
      el('span', 'subtask-name clamp', t.名称),
      t.目标 ? sensitive(t.目标, 'subtask-goal clamp') : null,
    ], closed.has(t.状态) ? 'subtask-tile closed' : 'subtask-tile')));
    if (!shown.length) grid.replaceChildren(el('div', 'empty-state', state.openOnly ? '当前分组无未结案子任务' : '暂无子任务'));
  }

  plan.addEventListener('click', () => { state.extra = false; draw(); });
  extra.addEventListener('click', () => { state.extra = true; draw(); });
  check.addEventListener('change', () => { state.openOnly = check.checked; draw(); });
  draw();
  return el('section', 'stack project-open',
    el('div', 'row wrap', project.grouped===false ? el('h3','','子任务 · '+project.plan_tasks.length) : el('div', 'segmented', plan, extra),
      el('label', 'check-inline push', check, el('span', '', '仅看未结案'))),
    grid);
}

function issueRow(item) {
  const meta = joinMeta([item.协调, '影响' + (item.影响 || '局部'), '补充 ' + (item.补充数 ?? 0)]);
  return el('div', 'feed-entry',
    el('div', 'row wrap', sensitive(item.事项), el('span', item.影响 === '整体' ? 'tone-danger push' : 'meta push', meta)),
    item.协调单
      ? el('div', 'row wrap tight', el('span', 'meta', '协调单'), taskLink(item.协调单), statusText(item.协调单状态), sensitive(item.协调单名称))
      : el('span', 'meta', '未关联协调单'));
}

function eventRow(event) {
  return el('div', 'feed-entry',
    el('div', 'row wrap', timestamp(event.收取), el('strong', '', event.项目事件 || event.类型),
      statusText(event.通知), event.协调单 ? taskLink(event.协调单) : null),
    event.事项 ? sensitive(event.事项) : null,
    (event.进度 || event.结果) ? sensitive(event.进度 || event.结果, 'clamp meta') : null);
}

function projectSheet(p) {
  const owner = el('div', 'owner', p.lead ? actorRow(p.lead, '项目负责人') : null);
  owner.dataset.project = p.project_id;
  const events = [...p.events].sort((a, b) => b.收取.localeCompare(a.收取));
  return el('article', 'project-sheet',
    el('div', 'project-head',
      el('div', 'title-pair', taskLink(p.project_id), el('h2', '', p.统筹.名称), statusText(p.统筹.状态)),
      p.lead ? owner : null),
    p.目标 ? sensitive(p.目标, 'project-goal') : null,
    p.grouped===false ? completionCell('已完成子任务',p.plan_tasks) : el('div', 'project-metrics',
      completionCell('原计划完成', p.plan_tasks, p.原计划完成 ?? '未登记'),
      completionCell('追加完成', p.extra_tasks),
      el('div', 'metric-cell', el('span', 'meta', '追加总数'), el('strong', '', String(p.追加数 ?? p.extra_tasks.length))),
      el('div', 'metric-cell', el('span', 'meta', '独验通过'), el('strong', 'tone-ok', String(p.独验通过?.length ?? '-'))),
      el('div', 'metric-cell', el('span', 'meta', '免验收'), el('strong', '', String(p.免验收?.length ?? '-')))),
    p.grouped===false ? null : gateStrip(p.final_audit),
    distribution(p),
    matrix(p),
    p.grouped===false ? null : el('div', 'project-feeds',
      el('div', 'feed-col',
        el('div', 'title-pair', el('h3', '', '未解除协调事项'), el('span', 'meta', String(p.open_issues.length))),
        el('div', 'feed-list', p.open_issues.length ? p.open_issues.map(issueRow) : el('p', 'empty-state', '暂无未解除事项'))),
      el('div', 'feed-col',
        el('div', 'title-pair', el('h3', '', '项目事件流'), el('span', 'meta', String(events.length))),
        el('div', 'feed-list', events.length ? events.map(eventRow) : el('p', 'empty-state', '暂无项目事件')))));
}

export function renderProjects(projects) {
  const root = $('#projects');
  const active = projects.filter(p => !closed.has(p.统筹.状态));
  const archived = projects.filter(p => closed.has(p.统筹.状态));
  if (scope === 'archived' && !archived.length) scope = 'active';
  const visible = scope === 'archived' ? archived : active;
  if (!visible.some(p => p.project_id === selected)) selected = '';
  root.replaceChildren();

  const summary = scope === 'archived'
    ? '已完成与已取消项目 · 共 ' + archived.length + ' 项'
    : '进行中统筹项目 · 共 ' + active.length + ' 项' + (archived.length ? '（另有 ' + archived.length + ' 项已归档）' : '');
  root.append(el('div', 'section-head workspace-head',
    el('div', 'title-pair', el('h2', '', '项目统筹'), el('span', 'meta', summary))));

  if (!projects.length) {
    root.append(el('div', 'empty-state', '暂无已登记的统筹项目'));
    return;
  }

  const toolbar = el('div', 'workspace-bar project-toolbar');
  if (archived.length) {
    const activeBtn = button(['活跃项目 ', el('span', 'seg-count', String(active.length))]);
    activeBtn.dataset.projectScope='active';
    activeBtn.setAttribute('aria-pressed', String(scope === 'active'));
    activeBtn.addEventListener('click', () => { scope = 'active'; selected = ''; renderProjects(projects); });
    const archivedBtn = button(['已归档 ', el('span', 'seg-count', String(archived.length))]);
    archivedBtn.dataset.projectScope='archived';
    archivedBtn.setAttribute('aria-pressed', String(scope === 'archived'));
    archivedBtn.addEventListener('click', () => { scope = 'archived'; selected = ''; renderProjects(projects); });
    toolbar.append(el('div', 'segmented', activeBtn, archivedBtn));
  }
  if (visible.length > 1) {
    const label = scope === 'archived' ? '全部已归档项目' : '全部活跃项目';
    const select = el('select', 'project-switcher',
      new Option(label + ' (' + visible.length + ')', ''),
      visible.map(p => new Option(p.project_id + ' ' + p.统筹.名称, p.project_id)));
    select.setAttribute('aria-label', '切换项目');
    select.value = selected;
    select.addEventListener('change', () => { selected = select.value; renderProjects(projects); });
    toolbar.append(select);
  }
  if (toolbar.childElementCount) root.append(toolbar);

  if (!visible.length) {
    root.append(el('div', 'empty-state', scope === 'archived' ? '暂无已归档的统筹项目' : '暂无进行中的统筹项目'));
    return;
  }
  for (const project of visible) {
    if (!selected || selected === project.project_id) root.append(projectSheet(project));
  }
}
