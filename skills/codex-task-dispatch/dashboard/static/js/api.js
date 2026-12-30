// 每块视图只接受最近一次请求；后台轻刷不抢占尚未完成的请求。
export const capabilities = { full: true, clearRestricted: false };
export const fetchPage = path => fetch(path, {cache:'no-store'});
const requests = new Map();

export function cancel(key) {
  requests.get(key)?.abort();
  requests.delete(key);
}

export async function read(key, path, render, onError, background = false) {
  if (background && requests.has(key)) return;
  cancel(key);
  const controller = new AbortController();
  requests.set(key, controller);
  const timeout = setTimeout(() => controller.abort(), 12000);
  try {
    const response = await fetch(path, { signal: controller.signal, cache: 'no-store' });
    if (!response.ok) throw new Error(String(response.status));
    const data = await response.json();
    if (requests.get(key) === controller) render(data);
  } catch (error) {
    if (requests.get(key) === controller) onError(error);
  } finally {
    clearTimeout(timeout);
    if (requests.get(key) === controller) requests.delete(key);
  }
}

export function subscribe({ status, state, refresh, overview, running }) {
  let source, retry, poll, debounce, deadline, version;
  let stopped = false;
  function fallback() {
    if (stopped) return;
    clearTimeout(retry);
    source?.close();
    source = null;
    version = undefined;
    clearTimeout(deadline);
    status('轮询降级', 'amber');
    poll ??= setInterval(() => refresh(false, true), 5000);
    retry = setTimeout(connect, 15000);
  }
  function connect() {
    try {
      source = new EventSource('/api/events');
    } catch {
      fallback();
      return;
    }
    const current = source;
    deadline = setTimeout(fallback, 8000);
    current.addEventListener('error', () => { if (current === source) fallback(); });
    current.addEventListener('state', event => {
      if (stopped || current !== source) return;
      let data;
      try {
        data = JSON.parse(event.data);
      } catch {
        fallback();
        return;
      }
      clearTimeout(deadline);
      clearInterval(poll);
      poll = null;
      status('SSE 实时', 'green');
      state(data);
      if (data.version !== version) {
        version = data.version;
        clearTimeout(debounce);
        debounce = setTimeout(() => refresh(), 250);
      }
    });
  }
  status('连接中', 'neutral');
  connect();
  // 会话事件不在 version_token 中。
  const sessions = setInterval(() => { if (!poll) overview(true); }, 5000);
  const workers = setInterval(running, 4000);
  return () => {
    stopped = true;
    source?.close();
    clearInterval(sessions);
    clearInterval(workers);
    clearInterval(poll);
    clearTimeout(retry);
    clearTimeout(deadline);
    clearTimeout(debounce);
    for (const key of ['overview', 'running', 'board', 'projects']) cancel(key);
    status('已暂停', 'neutral');
  };
}
