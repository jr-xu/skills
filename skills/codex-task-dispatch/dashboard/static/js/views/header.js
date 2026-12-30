import { $, el, button, statusText, sensitive, timestamp, taskLink, joinMeta } from '../format.js';

export function actorRow(actor, label) {
  if (actor.host === 'agy') label = 'AGY ' + label;
  const row = actor.thread_id
    ? button(null, 'rail-row', '点击复制 ' + label + ' 会话编号')
    : el('div', 'rail-row');
  if (actor.thread_id) row.dataset.copy = actor.thread_id;
  const spec = joinMeta([actor.model, actor.effort]);
  row.append(
    el('span', 'rail-row-name', label),
    statusText(actor.state, { live: actor.state === 'busy' }),
    el('span', 'rail-row-detail truncate', spec || '未记录配置'),
    timestamp(actor.last_event_at),
  );
  return row;
}

let heartbeat;
export function setHeartbeat(state) {
  const hosts = !state.limited && state.hosts_status ? state.enabled_hosts : null;
  const disabled = hosts?.length === 0;
  const pulseLabel = state.limited ? '镜像心跳' : '调度心跳';
  let pulse = pulseLabel + ' ' + (state.heartbeat || '未记录');
  let age = state.heartbeat ? state.heartbeat_age_sec : null;
  if (hosts?.includes('agy')) {
    pulse = hosts.map(host => (host === 'agy' ? 'AGY' : 'Codex') + ' 心跳 ' +
      (state.hosts_status[host].heartbeat || '未记录')).join(' · ');
    const ages = hosts.map(host => state.hosts_status[host].heartbeat_age_sec);
    age = ages.includes(null) ? null : Math.max(...ages);
  }
  if (disabled) pulse = '调度已停用';
  heartbeat = { limited: state.limited, offline: state.offline, disabled, age,
    stale: state.heartbeat_stale, at: Date.now() };
  const update = '数据更新 ' + (state.data_updated_at || '未记录');
  const detail = state.limited ? '最近成功校对和最近任务快照变更' : '最近调度心跳和本机记录文件提交';
  $('#pulse').title = pulse + ' · ' + update;
  $('#source-note').hidden = false;
  const times = $('#sync-times');
  if (times) {
    times.title = detail + ' · 北京时间';
    $('#heartbeat-time').textContent = pulse;
  }
  $('#stamp').textContent = update;
  const sheetStamp = $('#sheet-stamp');
  if (sheetStamp) sheetStamp.textContent = pulse + ' · ' + update + ' · 北京时间';
  tickHeartbeat();
}

export function tickHeartbeat() {
  if (!heartbeat) return;
  const elapsed = Math.max(0, Math.floor((Date.now() - heartbeat.at) / 1000));
  const age = heartbeat.age == null ? null : heartbeat.age + elapsed;
  const stale = !heartbeat.disabled && (heartbeat.stale || age == null || age > (heartbeat.limited?120:180));
  const toneClass = heartbeat.disabled ? 'tone-muted' : heartbeat.offline ? 'tone-warn'
    : stale ? 'tone-danger' : age > 60 ? 'tone-warn' : 'tone-ok';
  const stateLabel = heartbeat.disabled ? '已停用' : heartbeat.offline ? '离线快照' : age == null ? '未记录'
    : heartbeat.limited ? (stale ? '已过期' : '已同步') : stale ? '心跳陈旧' : age > 60 ? '刷新延迟' : '运行正常';
  $('#pulse-state').className = 'state-text ' + toneClass;
  $('#pulse-state').textContent = stateLabel;
  $('#age').className = 'display-num ' + (stale ? 'tone-danger' : '');
  $('#age').textContent = age == null ? '-' : age + 's';
  $('#countdown').textContent = heartbeat.disabled ? '' : age == null ? '周期 60s' : age > 60 ? '超时 ' + (age - 60) + 's' : '下次 ' + (60 - age) + 's';
  const bar = $('#beat');
  bar.className = toneClass;
  bar.value = age == null ? 0 : Math.max(0, 60 - age);
}

const groups = [
  ['pending_inbox', '待领取收件箱'],
  ['backlogs', '升级积压'],
  ['cancelling', '取消中任务'],
  ['open_issues', '未解除协调事项'],
  ['unhealthy_services', '异常服务'],
];

function alertColumn(name, rows) {
  const col = el('div', 'alert-col',
    el('div', 'alert-col-head', el('h3', '', name), el('span', 'meta', String(rows.length))));
  if (!rows.length) {
    col.append(el('p', 'meta', '无'));
    return col;
  }
  for (const r of rows) {
    const meta = joinMeta([r.target_role, r.类型, r.通知, r.健康, r.升级时间 || r.收取]);
    const item = taskLink(r.编号, [
      el('span', 'row wrap tight', el('strong', 'tone-accent', r.编号), el('span', '', r.名称)),
      meta && el('span', 'meta', meta),
    ], 'alert-item');
    const body = r.事项 || r.下一步 || r.检查记录;
    if (body) item.append(sensitive(body, 'clamp meta'));
    col.append(item);
    if (r.协调单) {
      col.append(el('div', 'row tight', el('span', 'meta', '关联协调单'), taskLink(r.协调单)));
    }
  }
  return col;
}

export function renderOverview(data) {
  setHeartbeat(data);
  const { counts, alerts, actors, services } = data;
  if(data.limited){
    $('#pulse .rail-label').textContent='云端校对';
    $('#sessions-cell').hidden=true;
    $('#alert-toggle').closest('.rail-cell').hidden=true;
  }
  $('#pending').hidden = !data.transaction_pending;
  $('#stats').replaceChildren(...[
    ['活跃任务', counts.active, '', 'board'],
    ['在途执行', data.running_count, data.running_count ? 'tone-active' : '', 'board'],
    ['历史归档', counts.closed, '', 'archive'],
  ].map(([label, value, color, jumpTab]) => {
    const btn = button([el('strong', color, String(value)), el('span', 'meta', label)], 'ledger-stat ledger-stat-btn', '切换到' + (jumpTab === 'archive' ? '任务归档' : '任务看板'));
    btn.dataset.jumpTab = jumpTab;
    return btn;
  }));

  $('#services').replaceChildren(...services.map(s =>
    taskLink(s.编号, [
      el('span', 'rail-row-name tone-accent', s.编号),
      el('span', 'rail-row-name', s.名称),
      statusText(s.状态 === '已停用' ? s.状态 : s.健康),
      sensitive(s.检查记录 || '暂无检查记录', 'rail-row-detail truncate'),
    ], 'rail-row')));

  const codexLabel = data.enabled_hosts?.includes('agy') ? 'Codex 统一入口' : '统一入口 HUB';
  $('#actors').replaceChildren(...actors.map(a => {
    const hubLabel = a.host === 'agy' ? '统一入口' : codexLabel;
    return actorRow(a, a.project_id ? '负责人 ' + a.project_id : hubLabel);
  }));

  const busyCount = actors.filter(a => a.state === 'busy').length;
  const badSvc = services.filter(s => s.状态 === '监测中' && s.健康 !== '在线').length;
  const summaryParts = [];
  if (badSvc) summaryParts.push(badSvc + ' 项服务需检查');
  else if (services.length) summaryParts.push('服务在线');
  const unknownCount = actors.filter(a => a.state === 'unknown').length;
  if (busyCount) summaryParts.push(busyCount + ' 个会话运行中');
  if (unknownCount) summaryParts.push(unknownCount + ' 个会话状态未知');
  if (!busyCount && !unknownCount) summaryParts.push(actors.length + ' 个会话空闲');
  const summaryNode = $('#sessions-summary');
  if (summaryNode) {
    summaryNode.textContent = summaryParts.join(' · ');
    summaryNode.className = 'meta mobile-only ' + (badSvc ? 'tone-danger' : busyCount ? 'tone-active' : '');
  }

  for (const owner of document.querySelectorAll('.owner[data-project]')) {
    const lead = actors.find(a => a.project_id === owner.dataset.project);
    if (lead) owner.replaceChildren(actorRow(lead, '项目负责人'));
  }

  const count = alerts.alert_count;
  $('#alert-total').textContent = String(count);
  $('#alert-toggle').classList.toggle('has-alerts', count > 0);
  $('#alerts').replaceChildren(...groups.map(([key, label]) => alertColumn(label, alerts[key])));
}

$('#alert-toggle').addEventListener('click', () => {
  const panel = $('#alerts');
  panel.hidden = !panel.hidden;
  $('#alert-toggle').setAttribute('aria-expanded', String(!panel.hidden));
  $('#expand').textContent = panel.hidden ? '展开明细' : '收起明细';
});

const sessionsToggle = $('#sessions-toggle');
if (sessionsToggle) {
  sessionsToggle.addEventListener('click', () => {
    const cell = $('#sessions-cell');
    const expanded = cell.classList.toggle('sessions-open');
    sessionsToggle.setAttribute('aria-expanded', String(expanded));
  });
}
