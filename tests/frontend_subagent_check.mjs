// DOM 桩 SSE 模拟：验证子 Agent 事件不串入主回复气泡，且子 Span 详情可见。
// 用法：node tests/frontend_subagent_check.mjs <sse_file>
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
localStorage.setItem('devflow.session_id', 'restored-id');
const context = {
  console,
  localStorage,
  location: { protocol: 'http:' },
  document,
  navigator: {},
  TextDecoder,
  AbortController,
  setTimeout: () => 0,
  clearTimeout: () => {},
  setInterval: () => 0,
  Date,
  Math,
  JSON,
  fetch: async (url) => {
    if (String(url).endsWith('/api/health')) {
      return { ok: true, json: async () => ({ key_configured: true, sessions: { persistence: 'sqlite' } }) };
    }
    if (String(url).endsWith('/api/chat/stream')) {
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

const html = fs.readFileSync(path.resolve('E:/DevFlowVisualization/index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
vm.createContext(context);
vm.runInContext(script, context, { filename: 'index.html' });

els.get('chatInput').value = '读取 README.md 前 60 行总结启动方式';
await vm.runInContext('sendChat()', context);

const state = vm.runInContext('state', context);
const session = vm.runInContext('LIVE_SESSION', context);
const events = vm.runInContext('EVENTS', context);

assert.equal(state.busy, false, 'SSE 结束后应退出 busy');
assert.equal(session.turns.length, 1, '应完成 1 轮会话');
assert.equal(session.turns[0].answer, '主最终回答', '主回复气泡只含主 Agent 回答');
assert.ok(!state.liveReasoning.includes('子思考'), '主思考块不出现子 Agent 思考文本');

const childLlm = events.find(e => e && e.agentId && e.kind === 'llm' && e.payload && !e.active);
assert.ok(childLlm, '应存在子 Agent LLM Span');
assert.equal(childLlm.payload.output, '子内部摘要', '子增量写入子 LLM Span OUTPUT');
assert.ok(childLlm.span.think.includes('子思考'), '子推理写入子 LLM Span think');
assert.ok(childLlm.span.think.startsWith('子 Agent（文档阅读员）：'), '子 LLM Span 思考标注角色来源');
assert.ok(childLlm.parentSeq > 0, '子事件应指向委派边界 seq');

const chatHtml = els.get('chatBody').innerHTML;
assert.ok(chatHtml.includes('主最终回答'), '主回复卡片展示主回答');
assert.ok(!chatHtml.includes('子内部摘要'), '主回复卡片不得出现子 Agent 摘要');
assert.ok(!chatHtml.includes('子思考'), '主回复卡片不得出现子 Agent 思考');

const feedHtml = els.get('feed').innerHTML;
assert.ok(feedHtml.includes('SUB 文档阅读员'), '执行流水应显示子 Agent 徽标');
assert.ok(feedHtml.includes('k-sub'), '委派边界应使用 SUB 类别样式');
assert.ok(feedHtml.includes('is-sub'), '子事件应带缩进标记');

vm.runInContext(`state.selectedEvent = ${events.indexOf(childLlm)}; renderDetail();`, context);
const detailHtml = els.get('detail').innerHTML;
assert.ok(detailHtml.includes('所属子 Agent'), 'Span 详情应显示所属子 Agent');
assert.ok(detailHtml.includes('文档阅读员'), 'Span 详情应显示角色中文名');
assert.ok(detailHtml.includes('子循环 第'), '子 Span 详情圈数应标注子循环');
assert.ok(detailHtml.includes('子内部摘要'), '子 Span 详情可见子 OUTPUT');
assert.equal(els.get('detailKind').textContent.includes('SUB 文档阅读员'), true, '详情标题含子 Agent 标识');
assert.ok(chatHtml.includes('SUB <b>1</b>'), '回执卡应统计 1 次子 Agent 委派');

assert.equal(vm.runInContext('LIVE_SESSION.sessionId', context), 'restored-id', '初始化应从 localStorage 恢复 session_id');
assert.equal(els.get('metaPersist').classList.contains('show'), true, '持久化开启时展示 PERSIST 标识');
vm.runInContext('saveSessionId("saved-id")', context);
assert.equal(localStorage.getItem('devflow.session_id'), 'saved-id', 'done 后保存 session_id');
await vm.runInContext('resetSession()', context);
assert.equal(localStorage.getItem('devflow.session_id'), null, '新会话应清除 localStorage 中的 session_id');

console.log('frontend subagent SSE checks passed');
