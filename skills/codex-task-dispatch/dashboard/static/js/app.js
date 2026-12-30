import { cancel, read, subscribe, capabilities } from './api.js';
import { $, el } from './format.js';
import { renderOverview, setHeartbeat, tickHeartbeat } from './views/header.js';
import { renderWorkers, tickWorkers } from './views/workers.js';
import { initBoard, renderArchive, renderBoard, setCounts, tasksPath } from './views/board.js';
import { renderProjects } from './views/projects.js';
import { initDrawer, openTask, closeTask, updateRunning } from './views/drawer.js';
import { initAnalytics, refreshAnalytics, cancelAnalytics } from './views/analytics.js';

const drawer = $('#task-drawer');
const help = $('#help');
const prefs = $('#prefs-sheet');
let tab = 'board';
let workers = [];
let stop;
let toastTimer;
let updateReady = false;

function toast(message) {
  const node = $('#toast');
  (document.querySelector('dialog[open]') || document.body).append(node);
  node.textContent = message;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 2600);
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('已复制到剪贴板');
  } catch {
    toast('复制失败，请检查浏览器剪贴板权限');
  }
}

function syncThemeMeta(value) {
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', value === 'light' ? '#f3f5f8' : '#080c10');
  const label = $('#sheet-theme-label');
  if (label) label.textContent = value === 'light' ? '当前建筑银石浅色主题' : '当前深海墨色主题';
}

function setting(key, value) {
  document.documentElement.dataset[key] = value;
  if (key === 'privacy') {
    const on = String(value === 'on');
    $('#privacy-note').hidden = !on;
    $('#detail-reveal').hidden = !on;
    $('#privacy').setAttribute('aria-checked', on);
    const sheetPrivacy = $('#sheet-privacy');
    if (sheetPrivacy) sheetPrivacy.setAttribute('aria-checked', on);
  }
  if (key === 'theme') syncThemeMeta(value);
  try { localStorage.setItem(key, value); } catch { /* 禁用存储时仅本页生效 */ }
}

function theme() {
  setting('theme', document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
}

function privacy() {
  const hide=document.documentElement.dataset.privacy !== 'on';
  setting('privacy', hide ? 'on' : 'off');
  if(capabilities.clearRestricted){
    if(hide)document.body.style.visibility='hidden';
    reloadInterface();
  }
}

function reloadInterface() {
  try {sessionStorage.setItem('returnTab',tab)}catch{}
  location.reload();
}

try {
  if (localStorage.getItem('privacy') === 'on') setting('privacy', 'on');
  if (localStorage.getItem('theme') === 'light') setting('theme', 'light');
  else syncThemeMeta('dark');
} catch {
  syncThemeMeta('dark');
}

function routeTask() {
  const match = /^#task=([TS]-\d{3,})$/.exec(location.hash);
  if (match) openTask(match[1]);
  else if (drawer.open) closeTask();
}

document.addEventListener('click', e => {
  const target = e.target.closest('[data-copy], [data-task], [data-close], [data-jump-tab]');
  if (!target) return;
  const { copy: value, task, logs, jumpTab } = target.dataset;
  if (value) copy(value);
  else if (task) openTask(task, { requestId: logs });
  else if (jumpTab) switchTab(jumpTab);
  else if (target.hasAttribute('data-close')) target.closest('dialog').close();
});

for (const dialog of [drawer, help, prefs].filter(Boolean)) {
  dialog.addEventListener('click', e => {
    if (e.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) {
      dialog.close();
    }
  });
}

function snapshot(data) {
  if (data.transaction_pending || (Array.isArray(data) && data.some(row => row.transaction_pending))) {
    $('#pending').hidden = false;
  }
}

function load(key, name, path, render, background) {
  const region = $({
    board: '#results',
    archive: '#archive-results',
    projects: '#projects',
    running: '#workers',
    overview: '.telemetry-rail',
  }[key]);
  if (!region.firstElementChild) region.textContent = '正在读取' + name + '...';
  return read(key, path, data => {
    snapshot(data);
    render(data);
    region.removeAttribute('data-error');
  }, () => {
    if (!region.firstElementChild) region.textContent = '';
    region.dataset.error = name + '刷新失败，请重试';
    toast(region.dataset.error);
  }, background);
}

function overview(background = false) {
  return load('overview', '概览', '/api/overview', data => {
    renderOverview(data);
    setCounts(data.counts);
    if(data.sourceLabel){
      $('#source-note').hidden=false;
      $('#source-summary').textContent=data.sourceLabel;
      if (updateReady) {
        const update = el('button', 'text-btn accent', '有新版 · 更新界面');
        update.id = 'ui-update';
        update.type = 'button';
        update.title = '重新载入界面，清空当前筛选';
        update.addEventListener('click', reloadInterface);
        $('#source-summary').append(' ', update);
      }
    }
  }, background);
}

function loadWorkers(fresh, background) {
  return load('running', '在途执行', '/api/running' + (fresh ? '?fresh=1' : ''), data => {
    workers = data;
    renderWorkers(data);
    updateRunning(data);
  }, background);
}

function view(background = false) {
  if (tab === 'board') return load('board', '看板', tasksPath('board'), renderBoard, background);
  if (tab === 'archive') return load('archive', '归档', tasksPath('archive'), renderArchive, background);
  if (tab === 'projects') return load('projects', '项目', '/api/projects', renderProjects, background);
  return refreshAnalytics(background);
}

function refresh(fresh = false, background = false) {
  return Promise.all([overview(background), loadWorkers(fresh, background), view(background)]);
}

async function manual() {
  $('#reload').classList.add('spinning');
  await refresh(true);
  $('#reload').classList.remove('spinning');
}

function switchTab(next) {
  if (next === tab) return;
  if (tab === 'analytics') cancelAnalytics();
  else cancel(tab);
  tab = next;
  document.body.dataset.tab = tab;
  for (const button of document.querySelectorAll('[data-tab]')) {
    const current = button.dataset.tab === tab;
    if (current) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  for (const id of ['board', 'archive', 'projects', 'analytics']) {
    $('#' + id).hidden = id !== tab;
  }
  view();
  if (document.documentElement.hasAttribute('data-compact')) {
    window.scrollTo({ top: 0, behavior: 'instant' });
  }
}

const statusToneMap = { green: 'tone-ok', amber: 'tone-warn', neutral: 'tone-muted' };
function status(label, color) {
  if (label === '有新版，请刷新') {
    updateReady = true;
    const action = $('#sheet-reload');
    if (action) action.textContent = '更新界面';
  }
  const node = $('#connection');
  node.className = 'conn-status ' + (statusToneMap[color] || 'tone-muted');
  node.replaceChildren(el('i', color === 'green' ? 'dot dot-live' : 'dot'), label);
}

function toggleLive() {
  if (stop) {
    stop();
    cancelAnalytics();
    stop = null;
  } else {
    stop = subscribe({
      status, overview, refresh: () => refresh(false, true),
      state(data) { setHeartbeat(data); snapshot(data); },
      running() { if (workers.length) loadWorkers(true, true); },
    });
    refresh();
  }
  const active = String(Boolean(stop));
  $('#toggle-live').setAttribute('aria-checked', active);
  const sheetLive = $('#sheet-live');
  if (sheetLive) sheetLive.setAttribute('aria-checked', active);
}

function updateScrollHeader() {
  $('#topbar').classList.toggle('scrolled', window.scrollY > 4);
}

for(const reveal of document.querySelectorAll('[data-reveal]'))reveal.addEventListener('click',privacy);
$('#reload').addEventListener('click', manual);
$('#privacy').addEventListener('click', privacy);
$('#toggle-theme').addEventListener('click', theme);
$('#toggle-live').addEventListener('click', toggleLive);
$('#shortcuts').addEventListener('click', () => help.showModal());

const mobilePrefs = $('#mobile-prefs-btn');
if (mobilePrefs && prefs) mobilePrefs.addEventListener('click', () => prefs.showModal());
const sheetLive = $('#sheet-live');
if (sheetLive) sheetLive.addEventListener('click', toggleLive);
const sheetPrivacy = $('#sheet-privacy');
if (sheetPrivacy) sheetPrivacy.addEventListener('click', privacy);
const sheetTheme = $('#sheet-theme');
if (sheetTheme) sheetTheme.addEventListener('click', theme);
const sheetReload = $('#sheet-reload');
if (sheetReload) {
  sheetReload.addEventListener('click', async () => {
    if (updateReady) {
      reloadInterface();
      return;
    }
    await manual();
    if (prefs?.open) prefs.close();
    if(!document.querySelector('[data-error]')) toast('已刷新最新数据');
  });
}

for (const button of document.querySelectorAll('[data-tab]')) {
  button.addEventListener('click', () => switchTab(button.dataset.tab));
}
window.addEventListener('scroll', updateScrollHeader, { passive: true });
updateScrollHeader();

document.addEventListener('keydown', e => {
  if (e.isComposing || e.ctrlKey || e.metaKey || e.altKey || e.repeat) return;
  if (e.target.matches('input, textarea, select, [contenteditable]')) return;
  const key = e.key.toLowerCase();
  if (key === 'p') privacy();
  else if (key === 't') theme();
  else if (drawer.open || help.open || prefs?.open) return;
  else if (key === '?') help.showModal();
  else if (key === 'r') manual();
  else if (key === '/') {
    if (tab === 'archive') {
      $('#archive-query').focus();
      $('#archive-query').select();
    } else {
      switchTab('board');
      $('#query').focus();
      $('#query').select();
    }
  } else if (['1', '2', '3', '4'].includes(key)) {
    switchTab(['board', 'archive', 'projects', 'analytics'][Number(key) - 1]);
  } else return;
  e.preventDefault();
});

document.body.dataset.tab = tab;
initDrawer({ toast, copy, snapshot });
initAnalytics(snapshot);
window.addEventListener('hashchange', routeTask);
routeTask();
initBoard(
  () => { if (tab === 'board') view(); },
  () => { if (tab === 'archive') view(); },
);
if(capabilities.clearRestricted){
  try{
    const previous=sessionStorage.getItem('returnTab');
    sessionStorage.removeItem('returnTab');
    if(['archive','projects','analytics'].includes(previous))switchTab(previous);
  }catch{}
}
toggleLive();
setInterval(() => { tickHeartbeat(); tickWorkers(); }, 1000);
