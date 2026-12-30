import { $, el, icon, statusText, taskLink, copyButton, sensitive, timestamp, progress, number, percent, duration, joinMeta } from '../format.js';

function budgetMeter(label, used, max, ratio, normal) {
  const color = ratio >= 0.9 ? 'tone-danger' : ratio >= 0.7 ? 'tone-warn' : normal;
  return el('div', 'meter',
    el('div', 'meter-row',
      el('span', 'meta', label),
      el('span', 'row tight', el('span', 'meta', number(used) + ' / ' + number(max)), el('strong', color, percent(ratio)))),
    progress(label, ratio, color));
}

function codexMetrics(r, metrics) {
  if (!r.角色) {
    const fields = [['工具次数', r.工具次数], ['响应轮数', metrics?.响应数],
      ['输出 Token', metrics?.输出], ['思考 Token', metrics?.思考输出]];
    return el('div', 'worker-codex-stats', ...fields.map(([label,value]) =>
      el('div', 'codex-stat', el('div', 'meter-row', el('span', 'meta', label),
        el('strong', 'tone-active', r.统计遮蔽 ? '已遮蔽' : value == null ? '暂无' : number(value))))));
  }
  const toolVal = r.工具次数 == null ? '-' : number(r.工具次数) + ' 次';
  const toolSub = metrics?.响应数 != null ? '响应 ' + number(metrics.响应数) + ' 轮' : '无硬上限';
  const outVal = metrics?.输出 == null ? '-' : number(metrics.输出);
  const outSub = metrics?.思考输出 != null ? '含思考 ' + number(metrics.思考输出) : '本轮累计';
  return el('div', 'worker-codex-stats',
    el('div', 'codex-stat',
      el('div', 'meter-row',
        el('span', 'meta', '工具次数'),
        el('span', 'row tight', el('strong', 'tone-active', toolVal), el('span', 'meta', toolSub)))),
    el('div', 'codex-stat',
      el('div', 'meter-row',
        el('span', 'meta', '输出 Token'),
        el('span', 'row tight', el('strong', 'tone-accent', outVal), el('span', 'meta', outSub)))));
}

function subagentMetrics(r) {
  const bytesVal = r.结果字节 == null ? '等待写入' : number(r.结果字节) + ' B';
  const modeVal = r.允许命令 === false ? '仅文件只读' : 'VM 命令允许';
  const timeoutVal = r.超时分钟 ? r.超时分钟 + ' 分钟' : '-';
  return el('div', 'worker-codex-stats',
    el('div', 'codex-stat',
      el('div', 'meter-row',
        el('span', 'meta', 'result.md'),
        el('span', 'row tight', el('strong', 'tone-active', bytesVal), el('span', 'meta', r.子代理状态 || 'pending')))),
    el('div', 'codex-stat',
      el('div', 'meter-row',
        el('span', 'meta', '超时 / 权限'),
        el('span', 'row tight', el('strong', 'tone-accent', timeoutVal), el('span', 'meta', modeVal)))));
}

function workerCell(r) {
  const key = r.编号;
  const isCodex = r.角色 === 'codex';
  const isAgy = r.角色 === 'agy';
  const isDirect = isCodex || isAgy;
  const isSubagent = r.通道 === 'gemini-subagent';
  const roleLabel = !r.角色 ? r.类型 : r.角色 === 'audit' ? '独立验收'
    : isCodex ? 'Codex 委托' : isAgy ? 'AGY 委托' : isSubagent ? 'VM 子代理' : '执行';
  const clock = el('strong', 'worker-clock timer', duration(r.运行秒数));
  if (r.运行秒数 != null) clock.dataset.start = String(Date.now() - r.运行秒数 * 1000);
  const metrics = r.用量;
  const ratios = r.预算使用率 || {};

  const warnings = [];
  if (r.预算提醒?.length) warnings.push('已达预算: ' + r.预算提醒.join('、'));
  if (r.拦截次数) warnings.push('拦截 ' + r.拦截次数 + ' 次');
  if (metrics?.部分统计) warnings.push('部分统计');
  if (r.收尾原因) warnings.push(r.收尾原因);
  if (isSubagent && r.子代理状态 === 'needs_attention') warnings.push('Gemini.app 等待确认');

  const links = el('div', 'worker-links',
    copyButton('taskboard running ' + key, [icon('copy'), '命令'], '复制 running 命令'),
    taskLink(key, '详情', 'text-btn'));
  if (r.日志文件?.length && r.请求) {
    const logs = taskLink(key, '日志', 'text-btn accent');
    logs.dataset.logs = r.请求;
    links.append(logs);
  }

  const foot = !r.角色 ? el('div','worker-foot',el('span','meta',r.派发次数+' 次派发'),taskLink(key,'详情','text-btn accent')) : isDirect
    ? el('div', 'worker-foot',
        metrics ? el('span', '', '含缓存 ' + number(metrics.含缓存总量)) : null,
        r.缓存命中率 != null ? el('span', '', '命中率 ' + percent(r.缓存命中率)) : null,
        r.会话 ? copyButton(r.会话, [icon('copy'), '会话 ' + r.会话.slice(0, 8)], isAgy ? '复制 AGY 会话编号' : '复制 Codex 会话编号') : null,
        r.复用 != null ? el('span', '', r.复用 ? '复用会话' : '新建会话') : null,
        links)
    : isSubagent
      ? el('div', 'worker-foot',
          r.子代理任务 ? copyButton(r.子代理任务, [icon('copy'), r.子代理任务.slice(0, 14)], '复制子代理任务编号') : null,
          r.复用 != null ? el('span', '', r.复用 ? '复用会话' : '新建会话') : null,
          links)
      : el('div', 'worker-foot',
          el('span', '', '含缓存 ' + number(metrics?.含缓存总量)),
          el('span', '', '命中率 ' + percent(r.缓存命中率)),
          el('span', '', '拦截 ' + number(r.拦截次数 ?? 0)),
          links);

  const cell = el('article', 'worker-cell',
    el('div', 'worker-top',
      taskLink(key),
      el('span', 'meta', joinMeta([roleLabel, r.执行级别, r.本轮类型])),
      r.角色 ? clock : null),
    el('div', 'worker-title truncate', r.名称),
    r.目标 ? sensitive(r.目标, 'worker-goal clamp') : null,
    el('div', 'worker-meta',
      statusText(r.角色 === 'audit' && r.状态 === '运行中' ? '验收中' : r.状态, { live: r.状态 === '运行中' }),
      r.角色 && !isDirect && !isSubagent ? el('span', '', 'PID ' + (r.进程 ?? '-')) : null,
      isSubagent ? el('span', '', 'gemini-subagent') : null,
      isAgy && r.投递状态 && r.投递状态 !== r.状态 ? el('span', '', '投递状态 ' + r.投递状态) : null,
      isAgy && r.工作区 ? sensitive('工作区 ' + r.工作区, 'truncate') : null,
      r.角色 && el('span', '', joinMeta([r.模型 || '模型未知', r.推理强度 ? '推理 ' + r.推理强度 : null])),
      el('span', 'push', r.活动 || (r.角色 ? '等待输出':'最近活动')),
      timestamp(r.最近活动)),
    isDirect || !r.角色 ? codexMetrics(r, metrics) : isSubagent ? subagentMetrics(r) : el('div', 'worker-budgets',
      budgetMeter('工具次数', r.工具次数, r.预算?.工具次数, ratios.tool_ratio, 'tone-active'),
      budgetMeter('输出 Token', metrics?.输出, r.预算?.输出Token, ratios.output_ratio, 'tone-accent')),
    warnings.length ? el('div', 'worker-warn sensitive-text', warnings.join(' · ')) : null,
    foot);
  cell.dataset.task = key;
  return cell;
}

export function renderWorkers(rows) {
  const panel = $('#workers');
  if (!rows.length) {
    panel.replaceChildren(
      el('div', 'section-head compact',
        el('div', 'title-pair', el('h2', '', '在途执行'), el('span', 'meta', '当前没有运行中的委托任务'))));
    return;
  }
  panel.replaceChildren(
    el('div', 'section-head',
      el('div', 'title-pair', el('h2', '', '在途执行'), el('span', 'meta', rows.length + (rows[0]?.角色 ? ' 项运行中' : ' 项进行中或已派发')))),
    el('div', 'worker-rail', rows.map(workerCell)));
}

export function tickWorkers() {
  for (const timer of document.querySelectorAll('.timer[data-start]')) {
    timer.textContent = duration(Math.floor((Date.now() - Number(timer.dataset.start)) / 1000));
  }
}
