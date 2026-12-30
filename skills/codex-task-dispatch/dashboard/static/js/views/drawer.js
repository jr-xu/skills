import { cancel, read } from '../api.js';
import { $, el, button, statusText, taskStatus, icon, sensitive, taskLink, copyButton,
  number, percent, duration, joinMeta } from '../format.js';

const drawer = $('#task-drawer');
const detail = $('#detail');
const tabs = drawer.querySelectorAll('[data-pane]');
let ui, task, active, selectedRequest, current;
let workers = [];
const requests = new Map();

function text(value) {
  if (value == null) return '无';
  return typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value);
}

const foldObserver = new ResizeObserver(entries => {
  for (const { target } of entries) {
    if (target.classList.contains('folded')) {
      target.nextElementSibling.hidden = target.scrollHeight <= target.clientHeight;
    }
  }
});

function fold(value) {
  const body = sensitive(text(value), 'folded');
  const toggle = button('展开全文', 'text-btn accent');
  toggle.hidden = true;
  toggle.setAttribute('aria-expanded', 'false');
  toggle.addEventListener('click', () => {
    const folded = body.classList.toggle('folded');
    toggle.textContent = folded ? '展开全文' : '收起';
    toggle.setAttribute('aria-expanded', String(!folded));
  });
  const block = el('div', 'fold', body, toggle);
  foldObserver.observe(body);
  return block;
}

function fields(source, names) {
  const block = el('div', 'prose-section');
  for (const name of names) {
    if (source?.[name] != null && source[name] !== '') {
      block.append(el('div', 'prose-block', el('span', 'prose-label', name), fold(source[name])));
    }
  }
  return block;
}

function facts(entries) {
  const list = el('dl', 'facts-grid');
  for (const [label, value] of entries) {
    if (value != null && value !== '') {
      list.append(el('div', 'fact-cell', el('dt', '', label), el('dd', '', value)));
    }
  }
  return list;
}

function uuidLine(label, value) {
  if (!value) return null;
  return el('div', 'uuid-line', el('span', '', label), el('code', '', value),
    copyButton(value, icon('copy'), '复制' + label + ' UUID'));
}

function issueStrip(issue, linked) {
  const key = linked ? issue.编号 : issue.协调单;
  return el('article', 'gate-strip',
    el('strong', '', linked ? '关联项目' : '协调事项'),
    key ? taskLink(key) : null,
    issue.协调单状态 ? statusText(issue.协调单状态) : null,
    issue.协调单名称 ? sensitive(issue.协调单名称) : null,
    issue.影响 ? el('span', issue.影响 === '整体' ? 'tone-danger' : 'tone-warn', '影响' + issue.影响) : null,
    fields(issue, ['事项', '协调', '协调补充']));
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

function activeFact(data) {
  if (data.active_duration_sec == null) return '-';
  const live = data.duration_summary?.inflight_rounds > 0 ? ' (含在途)' : '';
  const node = el('strong', 'tone-accent', spanText(data.active_duration_sec) + live);
  node.title = duration(data.active_duration_sec);
  return node;
}

function spanFact(data) {
  if (data.total_span_sec == null) return '-';
  const node = el('span', '', spanText(data.total_span_sec));
  node.title = duration(data.total_span_sec);
  return node;
}

function gapFact(data) {
  const ratio = data.duration_summary?.active_ratio;
  const label = spanText(data.wait_gap_sec) + (ratio != null ? ' · 活跃占比 ' + percent(ratio) : '');
  return el('span', 'meta', label);
}

function jobDuration(job) {
  if (job.duration_sec != null) {
    return duration(job.duration_sec) + (job.in_flight ? ' (进行中)' : '');
  }
  return elapsed(job);
}

function codexBlock(cjob) {
  const policy = cjob.复用 ? '续用' : '新开';
  return el('section', 'job-block',
    el('div', 'row wrap',
      el('strong', '', 'Codex 委托'),
      el('span', 'meta', joinMeta([cjob.模型, cjob.推理强度])),
      cjob.in_flight ? statusText('运行中', { live: true }) : null),
    uuidLine('Codex 会话', cjob.会话),
    facts([
      ['登记时间', cjob.登记],
      ['结束时间', cjob.结束 || (cjob.in_flight ? '进行中' : '-')],
      ['耗时', jobDuration(cjob)],
      ['推理强度', cjob.推理强度 || '-'],
      ['会话策略', policy],
      ['终态事件', cjob.终态事件 || null],
    ]));
}

function agyBlock(ajob) {
  return el('section', 'job-block',
    el('div', 'row wrap',
      el('strong', '', 'AGY 委托'),
      el('span', 'meta', joinMeta([ajob.模型, ajob.推理强度])),
      ajob.in_flight && ajob.投递状态 === '已派发' ? statusText('运行中', { live: true }) : null),
    uuidLine('AGY 会话', ajob.会话),
    uuidLine('AGY 轮次', ajob.轮次),
    facts([
      ['登记时间', ajob.登记],
      ['投递状态', ajob.投递状态],
      ['实际投递时间', ajob.实际投递时间],
      ['结束时间', ajob.结束 || (ajob.in_flight ? '进行中' : '-')],
      ['耗时', jobDuration(ajob)],
      ['终态事件', ajob.终态事件],
      ['会话策略', joinMeta([ajob.复用 ? '续用' : '新开', ajob.会话策略])],
      ['工具次数', ajob.工具次数],
      ['输出 Token', ajob.用量?.输出],
      ['最终上下文', ajob.最终上下文],
    ]),
    fields(ajob, ['工作区', '项目ID']));
}

function countValue(r, value) {
  return r.统计遮蔽 ? '已遮蔽' : value == null ? '暂无' : number(value);
}

function overview(data) {
  const r = data.record;
  if(data.displayFields){
    const blocks=data.displayFields.map(([field,label])=>{
      const value=r[field]||'未填写';
      const item=el('section','task-note',el('h3','note-label',label,field==='验收依据'?statusText(r.验收):null),
        el('p','note-copy'+(!r[field]?' meta':value==='【已遮蔽】'?' tone-warn':''),value));
      item.dataset.field=field;
      return item;
    });
    const summary=el('section','stack usage-summary',el('h3','note-label','本轮用量'),
      facts([['工具次数',countValue(r, r.工具次数)],['响应轮数',countValue(r, r.用量?.响应数)],
        ['输出 Token',countValue(r, r.用量?.输出)],['思考 Token',countValue(r, r.用量?.思考输出)]]));
    return el('div','stack',summary,...blocks,
      facts([['状态',taskStatus(data.display_status ? { display_status: data.display_status } : r)],['回传',r.回传],['派发次数',String(r.round_count)],['所属项目',r.project_id?taskLink(r.project_id):null],['开始',r.开始时间],['最近活动',r.最近活动],['结束',r.结束时间]]),
      el('p','meta','未填写表示原字段为空。【已遮蔽】表示该内容在 Mac 端已过滤。'));
  }
  const issues = Object.entries(data.rework.未解决问题);
  const page = el('div', 'stack',
    data.next_hint ? el('div', 'hint-strip', el('strong', '', '下一步指引: '), sensitive(data.next_hint)) : null,
    facts([
      ['状态', statusText(data.display_status || taskStatus(r))],
      ['回传', r.回传],
      ['验收', statusText(r.验收)],
      ['验收策略', data.audit_policy || '-'],
      ['健康', r.健康 ? statusText(r.健康) : '-'],
      ['检查方式', sensitive(r.检查方式)],
      ['所属项目', data.project_id ? taskLink(data.project_id) : data.is_project ? '统筹项目' : '-'],
      ['累计退回', number(data.rework.累计退回)],
      ['执行耗时', activeFact(data)],
      ['总跨度', spanFact(data)],
      ...(data.wait_gap_sec != null && data.wait_gap_sec > 0 ? [['等待空隙', gapFact(data)]] : []),
      ...['开始时间', '最近活动', '结束时间', '归档时间'].map(k => [k, r[k] || '-']),
    ]),
    uuidLine('项目负责人会话', data.lead_thread_id),
    issues.length ? el('div', 'row wrap', el('span', 'meta', '未解决问题:'),
      issues.map(([name, n]) => el('span', 'tone-hold sensitive-text', name + ' × ' + n))) : null,
    data.linked_issue ? issueStrip(data.linked_issue, true) : null,
    data.open_issues.map(issue => issueStrip(issue, false)),
    fields(r, ['目标', '验收依据', '进度', '下一步', '结果', '检查记录', '来源']));

  if (r.补充?.length) {
    page.append(el('span', 'prose-label', '补充备注'),
      el('ol', 'notes-list', r.补充.map(note => el('li', '', fold(note)))));
  }
  page.append(el('span', 'prose-label', '产物清单 (' + data.artifacts.length + ')'));
  for (const item of data.artifacts) {
    const path = item.resolved_path || item.target;
    page.append(el('div', 'artifact-row',
      el('div', 'row wrap',
        sensitive(item.label),
        item.resolved_path
          ? statusText(item.exists ? '本地存在' : '本地缺失', { color: item.exists ? 'tone-ok' : 'tone-danger' })
          : el('span', 'meta', '非本地路径'),
        copyButton(path, [icon('copy'), '复制路径'], '复制产物路径')),
      el('code', 'sensitive-text', path)));
  }
  if (!data.artifacts.length) page.append(el('span', 'meta', '暂无产物'));
  return page;
}

function elapsed(job) {
  if (!job.登记 || !job.结束) return null;
  const parseTime = value => Date.parse(value.replace(' ', 'T'));
  const seconds = (parseTime(job.结束) - parseTime(job.登记)) / 1000;
  return seconds >= 0 ? duration(Math.floor(seconds)) : null;
}

function jobBlock(job, audit) {
  const isSubagent = job.通道 === 'gemini-subagent';
  const usage = job.usage_summary;
  const policy = job.复用 || job.会话策略 === '续用' ? '续用' : job.会话策略 || '新开';
  const head = el('div', 'row wrap',
    el('strong', audit ? 'tone-accent' : '', audit ? '独立验收' : '执行委托'),
    el('span', 'meta', joinMeta([isSubagent ? 'gemini-subagent' : 'cfuse', job.执行级别, job.本轮类型])),
    job.结果?.决定 ? statusText(job.结果.决定) : null);
  if (job.available_logs.length) {
    const logs = button(audit ? '查看验收日志' : '查看本轮日志', 'text-btn accent push');
    logs.addEventListener('click', () => selectPane('logs', job.请求));
    head.append(logs);
  }

  const notes = [];
  if (job.预算提醒?.length) notes.push('预算提醒: ' + job.预算提醒.join('、'));
  if (job.预算统计?.收尾原因) notes.push(job.预算统计.收尾原因);
  if (job.自动对账) notes.push('迟到 DONE 自动对账');
  for (const key of ['异常类型', '子代理错误', '断流次数', '连续断流', '自动恢复', '空正文补抽', '用量不全', '恢复待核']) {
    if (job[key]) notes.push(key + ': ' + text(job[key]));
  }

  const factRows = isSubagent
    ? [
        ['登记时间', job.登记],
        ['结束时间', job.结束 || (job.in_flight ? '进行中' : null)],
        ['耗时', jobDuration(job)],
        ['子代理状态', job.子代理状态 || '-'],
        ['超时上限', job.超时分钟 ? job.超时分钟 + ' 分钟' : '-'],
        ['命令权限', job.允许命令 === false ? '仅文件只读' : 'VM 允许命令'],
        ['审批模式', job.审批模式 || '-'],
        ['会话策略', policy],
        ['result.md 大小', job.结果字节 != null ? number(job.结果字节) + ' 字节' : null],
      ]
    : [
        ['登记时间', job.登记],
        ['结束时间', job.结束 || (job.in_flight ? '进行中' : null)],
        ['耗时', jobDuration(job)],
        ['推理强度', job.启动强度 || '-'],
        ['强度依据', job.强度依据 ? sensitive(job.强度依据) : null],
        ['会话策略', policy],
        ['上次上下文', number(job.上次上下文)],
        ['最终上下文', number(job.最终上下文)],
      ];

  const block = el('section', audit ? 'job-block audit' : 'job-block',
    head,
    audit ? uuidLine('验收轮次', job.请求) : null,
    audit ? uuidLine('独立验收会话', job.会话) : null,
    isSubagent && job.子代理任务 ? uuidLine('子代理任务', job.子代理任务) : null,
    isSubagent && job.子代理会话 ? uuidLine('子代理会话', job.子代理会话) : null,
    facts(factRows),
    isSubagent
      ? null
      : usage
        ? el('div', 'row wrap meta',
          el('strong', '', '含缓存 ' + number(usage.total_with_cache)),
          '输入 ' + number(usage.input_tokens),
          '输出 ' + number(usage.output_tokens),
          '缓存命中 ' + percent(usage.cache_hit_rate))
        : el('span', 'meta', '暂无用量统计'),
    notes.length ? el('div', 'tone-hold meta sensitive-text', notes.join(' · ')) : null,
    fields(job, ['断点', '结果文件', '工作区', '标准']));

  if (audit) {
    block.append(fields(job.结果, ['结论', '证据', '风险']),
      fields(job.执行通知, ['投递核查', '恢复通知', '升级通知']));
  }
  return block;
}

function roundBody(item) {
  const { Codex委托: codexJob, AGY委托: agyJob } = item;
  const body = el('div', 'round-body',
    uuidLine('执行轮次', item.执行轮次),
    uuidLine('来源会话', item.来源会话),
    facts(['登记', '收取', '验收收取', '核验时间', '通知'].map(k => [k, item[k]])),
    item.执行委托 ? jobBlock(item.执行委托, false) : null,
    codexJob ? codexBlock(codexJob) : null,
    agyJob ? agyBlock(agyJob) : null,
    fields(item, ['结论', '证据', '风险', '事项', '协调', '影响', '协调补充']));
  if (item.验收证据) {
    const proof = item.验收证据;
    body.append(el('span', 'prose-label', '验收证据'));
    if (proof.验收轮次) body.append(uuidLine('验收轮次', proof.验收轮次));
    body.append(fields({ ...proof, 免验收理由: proof.理由 }, ['免验收理由', '独立依据', '标准']));
  }
  if (item.复核) body.append(el('span', 'prose-label', '复核记录'), fields(item.复核, ['问题', '依据', '下一步']));
  body.append(fields(item, ['重开核对']));
  for (const audit of item.验收委托 || []) body.append(jobBlock(audit, true));
  body.append(fields(item, ['投递核查', '恢复通知', '升级通知']));
  return body;
}

function timeline(items) {
  if (!items.length) return el('div', 'empty-state', '暂无调度记录');
  return el('div', 'timeline', items.map((item, index) => {
    const anomalies = ['配置异常', '归档阻塞', '取消后收取'].filter(k => item[k]);
    const head = el('summary', '',
      el('strong', '', '第 ' + (items.length - index) + ' 轮'),
      el('time', '', item.登记),
      item.active_duration_sec != null ? el('span', 'meta tone-accent', '执行 ' + spanText(item.active_duration_sec)) : null,
      item.类型 ? statusText(item.类型) : null,
      item.决定 ? statusText(item.决定) : null,
      item.负责人交付 ? el('span', 'meta tone-accent', '负责人交付') : null,
      anomalies.length ? el('span', 'meta tone-danger', anomalies.join(' · ')) : null);
    const round = el('details', 'round-item', head);
    if (!index) {
      round.open = true;
      round.append(roundBody(item));
    } else {
      round.addEventListener('toggle', () => round.append(roundBody(item)), { once: true });
    }
    return round;
  }));
}

const actionTone = { add: 'tone-ok', update: 'tone-active', archive: 'tone-accent', reopen: 'tone-hold', note: 'tone-muted' };

export function changeCard(item, preview = false) {
  const diffs = preview ? item.diffs.slice(0, 3) : item.diffs;
  const card = el('article', 'change-item',
    el('div', 'row wrap',
      el('time', '', item.时间),
      el('strong', actionTone[item.操作] || 'tone-muted', item.操作),
      preview ? taskLink(item.编号) : null,
      preview && item.diffs.length > 3 ? el('span', 'meta', '共 ' + item.diffs.length + ' 项变更') : null));
  if (!diffs.length) {
    card.append(el('span', 'meta', '无字段变化'));
  } else {
    card.append(el('table', 'diff-table',
      el('thead', '', el('tr', '', ['字段', '变更前', '变更后'].map(label => el('th', '', label)))),
      el('tbody', '', diffs.map(d => el('tr', '',
        el('td', '', d.field),
        el('td', 'before', fold(d.before)),
        el('td', 'after', fold(d.after)))))));
  }
  return card;
}

function historyPane() {
  const list = el('div', 'timeline');
  const more = button('加载更多', 'text-btn accent');
  const footer = el('div', 'row wrap', more);
  function load() {
    more.disabled = true;
    more.textContent = '正在读取变更...';
    const params = new URLSearchParams({ limit: '30', offset: String(list.childElementCount) });
    read('history', `/api/tasks/${encodeURIComponent(task)}/changelog?` + params, data => {
      ui.snapshot(data);
      list.append(...data.items.map(item => changeCard(item)));
      const count = '已显示 ' + list.childElementCount + ' / 共 ' + data.total + ' 条';
      if (!data.has_more) footer.replaceChildren(el('span', 'meta', data.total ? count : '暂无变更记录'));
      else {
        more.disabled = false;
        more.textContent = '加载更多 (' + count + ')';
      }
    }, () => {
      more.textContent = '读取失败，点击重试';
      more.disabled = false;
    });
  }
  more.addEventListener('click', load);
  load();
  return el('div', 'stack', list, footer);
}

function limitsStrip(info) {
  return el('div', 'limits-strip',
    ['level', 'calls', 'denied', 'completed', 'last_success', 'stop', 'advisory']
      .filter(key => info[key] != null)
      .map(key => el('div', 'limits-cell', el('span', 'meta code-text', key), sensitive(text(info[key])))));
}

function logPane() {
  if (!requests.size) return el('div', 'empty-state', '本任务暂无可查看的执行日志');
  const request = el('select', 'log-request');
  request.setAttribute('aria-label', '请求轮次');
  for (const [id, job] of requests) {
    request.append(new Option(joinMeta([job.角色, job.执行级别, job.登记, id.slice(0, 8)]), id));
  }
  if (selectedRequest && !requests.has(selectedRequest)) {
    const placeholder = new Option('原请求日志已不可用，请切换其他轮次', '');
    placeholder.disabled = true;
    request.prepend(placeholder);
    request.value = '';
  } else if (selectedRequest) {
    request.value = selectedRequest;
  }

  const file = el('select');
  file.setAttribute('aria-label', '日志文件');
  const size = el('select', '', [16, 32, 64, 128].map(kb => new Option(kb + ' KB', String(kb * 1024))));
  size.setAttribute('aria-label', '尾部大小');
  size.value = '32768';
  const reload = button([icon('refresh'), '刷新'], 'text-btn');
  const copy = button([icon('copy'), '复制日志'], 'text-btn');
  const info = el('span', 'meta');
  const metrics = el('div');
  const output = el('pre', 'log-view sensitive-text');

  function load() {
    copy.disabled = true;
    info.textContent = '读取中...';
    metrics.replaceChildren();
    output.textContent = '';
    const params = new URLSearchParams({ filename: file.value, tail_bytes: size.value });
    read('log', `/api/cfuse/${encodeURIComponent(request.value)}/logs?` + params, result => {
      info.textContent = joinMeta([
        number(result.total_bytes) + ' 字节',
        result.truncated ? '已截断，仅展示尾部' : '完整文件',
        '修改于 ' + new Date(result.mtime * 1000).toLocaleString('zh-CN'),
      ]);
      if (result.filename === 'limits.json' && result.parsed_json) metrics.append(limitsStrip(result.parsed_json));
      output.textContent = result.content;
      output.scrollTop = result.truncated ? output.scrollHeight : 0;
      copy.disabled = false;
    }, () => { info.textContent = '日志暂不可用，请刷新任务或切换文件。'; });
  }

  const tools = el('div', 'log-bar', file, size, reload, copy);
  function selectRequest() {
    tools.hidden = output.hidden = !request.value;
    if (!request.value) return;
    selectedRequest = request.value;
    const files = requests.get(selectedRequest).available_logs;
    file.replaceChildren(...files.map(name => new Option(name, name)));
    if (files.includes('result.md')) file.value = 'result.md';
    else if (files.includes('runner.log')) file.value = 'runner.log';
    load();
  }

  request.addEventListener('change', selectRequest);
  file.addEventListener('change', load);
  size.addEventListener('change', load);
  reload.addEventListener('click', load);
  copy.addEventListener('click', () => ui.copy(output.textContent));
  selectRequest();
  return el('div', 'stack', request, tools, info, metrics, output);
}

function selectPane(name, requestId) {
  active = name;
  for (const tab of tabs) {
    if (tab.dataset.pane === name) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
  }
  drawer.scrollTop = 0;
  for (const panel of detail.children) panel.hidden = panel.id !== 'pane-' + name;
  const panel = $('#pane-' + name);
  if (!panel) return;
  if (name === 'logs' && (requestId || !panel.hasChildNodes())) {
    if (requestId) selectedRequest = requestId;
    panel.replaceChildren(logPane());
  } else if (!panel.hasChildNodes()) {
    if (name === 'history') panel.append(historyPane());
    if (name === 'dispatches') panel.append(timeline(current.dispatches));
    if (name === 'overview') panel.append(overview(current));
  }
}

export function updateRunning(rows) {
  workers = rows;
  const indicator = $('#task-live');
  if (!indicator) return;
  const worker = rows.find(w => w.编号 === task);
  indicator.replaceChildren();
  if (worker) {
    const label = worker.角色 === 'audit' && worker.状态 === '运行中' ? '验收中' : worker.状态;
    indicator.append(statusText(label, { live: worker.状态 === '运行中' }));
  }
}

function renderTask(data) {
  ui.snapshot(data);
  const r = data.record;
  if (!r) {
    detail.textContent = '事务进行中，暂无已提交的任务快照。';
    return;
  }
  current = data;
  drawer.querySelector('.drawer-tabs').hidden=Boolean(data.displayFields);
  $('#task-commands').hidden=Boolean(data.displayFields);
  for (const item of data.dispatches) {
    for (const job of [item.执行委托, ...(item.验收委托 || [])]) {
      if (job?.available_logs.length) requests.set(job.请求, job);
    }
  }
  for (const worker of workers) {
    if (worker.编号 === task && worker.日志文件.length && !requests.has(worker.请求)) {
      requests.set(worker.请求, { ...worker, available_logs: worker.日志文件 });
    }
  }
  const live = el('span');
  live.id = 'task-live';
  $('#task-status').append(statusText(data.display_status || taskStatus(r)), el('span', 'meta', joinMeta([r.验收, r.回传])), live);
  updateRunning(workers);
  $('#task-name').textContent = r.名称;
  const bar = $('#task-commands');
  for (const key of ['brief_full', 'history', 'running', 'project']) {
    const command = data.cli_commands[key];
    if (command) {
      bar.append(copyButton(command, [icon('copy'), key === 'brief_full' ? 'brief --full' : key], '复制 ' + command));
    }
  }
  for (const field of ['来源会话', '执行轮次']) {
    const id = r[field] || data.dispatches[0]?.[field];
    if (id) bar.append(copyButton(id, [icon('copy'), field], '复制' + field + ' UUID'));
  }
  $('#round-count').textContent = '(' + data.dispatches.length + ')';
  $('#log-count').textContent = '(' + requests.size + ')';
  detail.replaceChildren();
  for (const tab of tabs) {
    const panel = el('section');
    panel.id = 'pane-' + tab.dataset.pane;
    detail.append(panel);
  }
  selectPane(active);
}

function reset() {
  for (const key of ['detail', 'history', 'log']) cancel(key);
  current = null;
  requests.clear();
  for (const id of ['task-status', 'task-name', 'task-commands', 'round-count', 'log-count', 'detail']) {
    $('#' + id).replaceChildren();
  }
}

export function openTask(key, { tab, requestId } = {}) {
  reset();
  task = key;
  selectedRequest = requestId;
  const pane = Array.from(tabs).find(t => t.dataset.pane === tab);
  selectPane(requestId ? 'logs' : pane?.dataset.pane || 'overview');
  history.replaceState(null, '', '#task=' + encodeURIComponent(key));
  $('#task-status').append(copyButton(key, [el('strong', 'tone-accent', key), icon('copy')], '复制任务编号'));
  detail.textContent = '正在读取任务详情...';
  if (!drawer.open) drawer.showModal();
  read('detail', `/api/tasks/${encodeURIComponent(key)}`, renderTask, () => {
    detail.textContent = '无法读取任务，请检查编号或刷新重试。';
    ui.toast('任务读取失败');
  });
}

export function closeTask() {
  if (drawer.open) drawer.close();
  reset();
  if (location.hash === '#task=' + encodeURIComponent(task)) {
    history.replaceState(null, '', location.pathname + location.search);
  }
  task = null;
}

export function initDrawer({ toast, copy, snapshot = () => {} }) {
  ui = { toast, copy, snapshot };
  for (const tab of tabs) tab.addEventListener('click', () => selectPane(tab.dataset.pane));
  $('#task-refresh').addEventListener('click', () => openTask(task, {
    tab: active, requestId: active === 'logs' ? selectedRequest : undefined,
  }));
  window.addEventListener('snapshot-updated',()=>{
    if(!task || !drawer.open || !current?.displayFields)return;
    const original=task,key=task;
    read('detail', `/api/tasks/${encodeURIComponent(key)}`, data=>{
      if(task!==original||!drawer.open||!data.record)return;
      if(JSON.stringify(data.record)===JSON.stringify(current.record))return;
      const top=drawer.scrollTop;
      reset();
      $('#task-status').append(copyButton(original,original,'复制任务编号'));
      renderTask(data);drawer.scrollTop=top;
    },()=>{if(task===original)closeTask()},true);
  });
  drawer.addEventListener('close', () => { if (!drawer.open && task) closeTask(); });
}
