const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('www/index.html', 'utf8');
assert.doesNotMatch(html, /<section[^>]*id="v-office"|<button[^>]*data-t="office"/);
assert.match(html, /class="view on" id="v-chat"/);
assert.match(html, /data-t="chat" class="on"/);
assert.match(html, /class="chat-status"/);
assert.match(html, /dots\.textContent='\.\.\.\.\.'/);
const source = html.match(/function renderChat\(\)\{[\s\S]*?\n\}/)?.[0];
assert.ok(source, 'renderChat() found');

class Element {
  constructor(cls = '') { this.className = cls; this.classList = { add: (...xs) => xs.forEach(x => { if (!this.className.split(' ').includes(x)) this.className += ' ' + x }), remove: (...xs) => { this.className = this.className.split(' ').filter(x => !xs.includes(x)).join(' ') } }; this.children = []; this.style = {}; }
  set innerHTML(value) { this.html = value; for (const cls of ['chat-name','chat-model','chat-status','chat-activity','chat-token']) this[cls] = new Element(); }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return this.text + this.children.map(x => x.textContent).join(''); }
  querySelector(selector) { return selector === '.empty' ? this.children.find(x => x.className === 'empty') || null : this[selector.slice(1)] || null; }
  appendChild(child) { this.children = this.children.filter(x => x !== child); this.children.push(child); child.parent = this; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(x => x !== this); }
  addEventListener() {}
}
const list = new Element();
const agent = { id: 'p', name: 'profile-one', state: 'working', model: 'vendor/model-1', tokens: 12345, tool: 'running task', last: 1 };
const S = { agents: new Map([['p', agent]]), chatRows: new Map() };
const context = { S, $: () => list, toMs: x => x || 0, chatMode: () => 'think', chatLogo: () => '<svg/>', fmt: n => String(n), document: { createElement: () => new Element() } };
vm.createContext(context);
vm.runInContext(source, context);
context.renderChat();
const row = S.chatRows.get('p');
assert.ok(row, 'working profile has a row');
assert.equal(row.name.textContent, 'profile-one');
assert.equal(row.model.textContent, 'vendor/model-1');
assert.equal(row.token.textContent, '12345 token');
assert.equal(row.status.textContent, 'BEKERJA.....');
assert.equal(row.status.children[0].textContent, '.....', 'working status has animated dots');
assert.equal(row.status.children[0].className, 'chat-dots');
assert.equal(row.activity.textContent, 'running task');
const retained = row.el;
agent.state = 'idle'; agent.tool = ''; agent.tokens = 12350;
context.renderChat();
assert.equal(S.chatRows.get('p').el, retained, 'status transition retains the row');
assert.equal(row.status.textContent, 'STANDBY');
assert.equal(row.activity.textContent, 'Aktivitas tidak tersedia');
assert.equal(row.token.textContent, '12350 token');
agent.state = 'error'; context.renderChat(); assert.equal(row.status.textContent, 'ERROR');
agent.state = 'offline'; context.renderChat(); assert.equal(row.status.textContent, 'OFFLINE');
S.agents.clear(); context.renderChat();
assert.equal(S.chatRows.size, 0, 'removed profiles are cleaned up');
console.log('PASS: Chat shows Hermes profile/model/tokens; active dots, status changes and retained message row; idle/error/offline and cleanup.');
