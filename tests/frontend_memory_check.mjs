// DOM 桩 SSE 模拟：验证 memory:recall Span 在前端的名称、徽章、筛选、详情与统计一致性。
// 用法：node tests/frontend_memory_check.mjs <sse_file>
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import assert from 'node:assert/strict';

const ssePath = process.argv[2];
if (!ssePath) throw new Error('缺少 SSE 轨迹文件路径');
const sseText = fs.readFileSync(ssePath, 'utf8');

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
    this._classes = new Set();
    const classes = this._classes;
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

let sseSent = false;
const store = new Map();
const localStorage = {
  getItem(k) { return store.has(k) ? store.get(k) : null; },
  setItem(k, v) { store.set(k, String(v)); },
  removeItem(k) { store.delete(k); },
};
const context = {
  console,
  localStorage,
  location: { protocol: 'http:' },
  document,
  navigator: {},
  TextDecoder,
  TextEncoder,
  AbortController,
  setTimeout: () => 0,
  clearTimeout: () => {},
  setInterval: () => 0,
  clearInterval: () => {},
  Date,
  Math,
  JSON,
  fetch: async (url) => {
    const u = String(url);
    if (u.endsWith('/api/health')) {
      return { ok: true, json: async () => ({ key_configured: true, tones: [], sessions: { persistence: 'sqlite' } }) };
    }
    if (u.includes('/api/sessions')) {
      return { ok: true, json: async () => ({ sessions: [] }) };
    }
    if (u.endsWith('/api/chat/stream')) {
      const encoder = new TextEncoder();
      return {
        ok: true,
        body: {
          getReader() {
            return {
              async read() {
                if (sseSent) return { done: true, value: undefined };
                sseSent = true;
                return { done: false, value: encoder.encode(sseText) };
              },
            };
          },
        },
      };
    }
    return { ok: false, status: 404 };
  },
};
context.window = context;
context.globalThis = context;

const html = fs.readFileSync(path.resolve('index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
vm.createContext(context);
vm.runInContext(script, context, { filename: 'index.html' });

els.get('chatInput').value = '推荐一杯咖啡';
await vm.runInContext('sendChat()', context);

const state = vm.runInContext('state', context);
const session = vm.runInContext('LIVE_SESSION', context);
const events = vm.runInContext('EVENTS', context);

assert.equal(state.busy, false, 'SSE 结束后应退出 busy');
assert.equal(session.turns.length, 1, '应完成 1 轮会话');
assert.equal(session.turns[0].answer, '推荐冰美式。', '主回复气泡只含模型回答');

const memIdx = events.findIndex(e => e && e.node === 'memory:recall' && e.kind === 'memory');
assert.ok(memIdx >= 0, 'EVENTS 中应存在 memory:recall Span');

const feedHtml = els.get('feed').innerHTML;
assert.ok(feedHtml.includes('MEM'), '执行流水应显示 MEM 绿色类别徽章');
assert.ok(feedHtml.includes('记忆召回'), '执行流水应显示 NAMES 中的「记忆召回」名称');
assert.ok(feedHtml.includes('k-mem'), '执行流水应使用 k-mem 样式类');

// 筛选 chip 名称解析与详情渲染
vm.runInContext("state.filterNode = 'memory:recall'; renderFeed();", context);
assert.equal(els.get('filterChip').textContent, '仅显示：记忆召回 ×', '筛选铭牌不得显示 undefined');
assert.ok(!els.get('feed').innerHTML.includes('undefined'), '流水渲染不得出现 undefined');

vm.runInContext(`state.selectedEvent = ${memIdx}; renderDetail();`, context);
const detailHtml = els.get('detail').innerHTML;
assert.ok(detailHtml.includes('INPUT') && detailHtml.includes('OUTPUT'), '记忆召回详情应展示 IN/OUT');
assert.ok(detailHtml.includes('memory:recall') || els.get('detailKind').textContent.length > 0, '详情应正常渲染');

// 费用与 token 统计只来自 llm Span（记忆召回 0 额外 token/费用）
const llmCost = events.filter(e => e && e.kind === 'llm' && !e.active).reduce((n, e) => n + e.span.cost, 0);
assert.ok(Math.abs(session.turns[0].cost - llmCost) < 1e-6, '回执卡费用应等于 LLM Span 费用之和');

console.log('frontend memory recall checks passed');
