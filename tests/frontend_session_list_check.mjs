// DOM 桩验证：会话列表渲染、切换恢复左侧对话、无轨迹存档提示与删除联动。
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import assert from 'node:assert/strict';

class El {
  constructor(id) {
    this.id = id;
    this.textContent = '';
    this.innerHTML = '';
    this.value = '';
    this.dataset = {};
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.clientHeight = 100;
    this.disabled = false;
    const classes = new Set();
    this._classes = classes;
    this.classList = {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      contains(c) { return classes.has(c); },
      toggle(c) { classes.has(c) ? classes.delete(c) : classes.add(c); },
    };
  }
  addEventListener() {}
  querySelectorAll() { return []; }
  querySelector() { return null; }
  focus() {}
}

const els = new Map();
const document = {
  getElementById(id) {
    if (!els.has(id)) els.set(id, new El(id));
    return els.get(id);
  },
  querySelectorAll() { return []; },
};

let sessions = [
  { id: 'sid-A', title: '北京今天天气如何？', turns: 1, cost_cny: 0.0123, tokens_in: 100, tokens_out: 50, busy: false },
  { id: 'sid-B', title: '列出项目根目录文件', turns: 2, cost_cny: 0.0456, tokens_in: 300, tokens_out: 120, busy: false },
];
const details = {
  'sid-A': {
    id: 'sid-A', title: '北京今天天气如何？', turns: 1, cost_cny: 0.0123,
    turns: [
      { turn: 1, user: '北京今天天气如何？', answer: '晴，25 度', usage: { prompt_tokens: 100, completion_tokens: 50 }, cost_cny: 0.0123, loops: 1, tools: ['get_weather'] },
    ],
  },
  'sid-B': {
    id: 'sid-B', title: '列出项目根目录文件', turns: 2, cost_cny: 0.0456,
    turns: [
      { turn: 1, user: '列出项目根目录文件', answer: 'README.md、index.html', usage: { prompt_tokens: 100, completion_tokens: 40 }, cost_cny: 0.0200, loops: 2, tools: ['fs_list_directory'] },
      { turn: 2, user: '再读一下 README', answer: '项目是 Agent 可视化控制台', usage: { prompt_tokens: 200, completion_tokens: 80 }, cost_cny: 0.0256, loops: 1, tools: ['fs_read_text_file'] },
    ],
  },
};
const store = new Map([['devflow.session_id', 'sid-A']]);
const localStorage = {
  getItem(k) { return store.has(k) ? store.get(k) : null; },
  setItem(k, v) { store.set(k, String(v)); },
  removeItem(k) { store.delete(k); },
};
const resets = [];
const context = {
  console, localStorage, location: { protocol: 'http:' }, document, navigator: {},
  TextDecoder, AbortController,
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, Date, Math, JSON,
  fetch: async (url, opts = {}) => {
    const u = String(url);
    const same = (p) => u.endsWith(p);
    if (same('/api/health')) {
      return { ok: true, json: async () => ({ key_configured: true, sessions: { persistence: 'sqlite' }, default_tone_id: 'default' }) };
    }
    if (u.includes('/api/sessions?')) {
      return { ok: true, json: async () => ({ sessions: sessions.map(s => ({ ...s })), active: sessions.length, max: 100 }) };
    }
    if (u.includes('/api/sessions/')) {
      const sid = decodeURIComponent(u.split('/api/sessions/')[1]);
      const d = details[sid];
      return d ? { ok: true, json: async () => d } : { ok: false, status: 404 };
    }
    if (same('/api/session/reset')) {
      const body = JSON.parse(opts.body || '{}');
      resets.push(body.session_id);
      sessions = sessions.filter(s => s.id !== body.session_id);
      return { ok: true, json: async () => ({ ok: true }) };
    }
    return { ok: false, status: 404 };
  },
};
context.window = context;
context.globalThis = context;

const html = fs.readFileSync(path.resolve('E:/DevFlowVisualization/index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
vm.createContext(context);
vm.runInContext(script, context, { filename: 'index.html' });

await new Promise(resolve => setImmediate(resolve));
await new Promise(resolve => setImmediate(resolve));
await new Promise(resolve => setImmediate(resolve));

const listHtml = els.get('sessionListBody').innerHTML;
assert.ok(listHtml.includes('北京今天天气如何？'), '会话列表应显示首轮提问派生的标题');
assert.ok(listHtml.includes('列出项目根目录文件'), '会话列表应显示多条会话');
assert.ok(listHtml.includes('active'), '当前会话应高亮');
const initialSession = vm.runInContext('LIVE_SESSION', context);
const initialState = vm.runInContext('state', context);
assert.equal(initialSession.sessionId, 'sid-A', '启动时应恢复 localStorage 中的会话');
assert.equal(initialSession.turns.length, 1, '启动时应从服务端重建左侧对话卡片');
assert.ok(els.get('chatBody').innerHTML.includes('晴，25 度'), '启动恢复应展示历史回答');
assert.ok(initialState.historyNotice.includes('历史会话无轨迹存档'), '启动恢复应标注无轨迹存档');

await vm.runInContext("selectSession('sid-B')", context);
const session = vm.runInContext('LIVE_SESSION', context);
const events = vm.runInContext('EVENTS', context);
const state = vm.runInContext('state', context);
assert.equal(session.sessionId, 'sid-B', '切换后应更新当前 session_id');
assert.equal(localStorage.getItem('devflow.session_id'), 'sid-B', '切换后应持久化 session_id');
assert.equal(session.turns.length, 2, '切换后应重建左侧两轮对话');
assert.equal(events.length, 0, '切换后右侧轨迹应清空');
assert.ok(els.get('feed').innerHTML.includes('历史会话无轨迹存档'), '右侧轨迹应提示无存档');
const chatHtml = els.get('chatBody').innerHTML;
assert.ok(chatHtml.includes('README.md、index.html'), '左侧卡片应还原历史回答');
assert.ok(chatHtml.includes('项目是 Agent 可视化控制台'), '左侧卡片应还原第二轮回答');
assert.ok(chatHtml.includes('¥0.0200') && chatHtml.includes('¥0.0256'), '历史卡片应还原逐轮费用');
assert.ok(els.get('sessionListBody').innerHTML.includes('¥0.0456'), '列表条目应显示会话累计费用');
assert.ok(els.get('sessionListBody').innerHTML.includes('active'), '列表选中态应跟随切换');

await vm.runInContext("deleteSession('sid-A')", context);
assert.deepEqual(resets, ['sid-A'], '删除应调用 /api/session/reset');
assert.ok(!els.get('sessionListBody').innerHTML.includes('北京今天天气如何？'), '删除后列表应移除该会话');

await vm.runInContext('resetSession()', context);
assert.deepEqual(resets, ['sid-A'], '新建会话不应调用 /api/session/reset 删除当前会话');
assert.equal(session.sessionId, null, '新会话应清空当前 session_id');
assert.equal(localStorage.getItem('devflow.session_id'), null, '新会话应清除 localStorage 中的 session_id');
assert.equal(session.turns.length, 0, '新会话应清空本地对话卡片');
assert.ok(els.get('sessionListBody').innerHTML.includes('列出项目根目录文件'), '新会话后旧会话仍保留在列表中');
assert.ok(!els.get('sessionListBody').innerHTML.includes('session-item active'), '新会话后列表不应高亮旧会话');

await vm.runInContext("deleteSession('sid-B')", context);
assert.deepEqual(resets, ['sid-A', 'sid-B'], '显式删除旧会话仍调用 /api/session/reset');
assert.ok(!els.get('sessionListBody').innerHTML.includes('列出项目根目录文件'), '删除后列表应移除该旧会话');

console.log('frontend session list checks passed');
