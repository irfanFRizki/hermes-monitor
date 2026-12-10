const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('www/index.html', 'utf8');
assert.doesNotMatch(html, /<section[^>]*id="v-office"|<button[^>]*data-t="office"/);
assert.match(html, /class="view on" id="v-chat"/);
assert.match(html, /data-t="chat" class="on"/);
assert.match(html, /@keyframes chat-bounce\{to\{transform:translateY\(-4px\)\}\}/);
assert.match(html, /async function fetchMessages\(profileId\)/);
assert.match(html, /\/hermes\/api\/messages\?profile=/);
assert.match(html, /&limit=10/);
assert.match(html, /Authorization:'Bearer '\+S\.cfg\.bkey/);
assert.match(html, /const DEMO_MESSAGES=/);
assert.match(html, /localStorage\.setItem\('hm_chat'/);
assert.match(html, /Clear Chat/);
assert.match(html, /\.chat-dots i:nth-child\(2\)\{animation-delay:\.15s\}/);
assert.match(html, /\.chat-dots i:nth-child\(3\)\{animation-delay:\.3s\}/);
assert.match(html, /prefers-reduced-motion:reduce\)\{\.chat-dots i\{animation:none\}\}/);
const source = html.match(/const DEMO_MESSAGES=\{[\s\S]*?\n/)[0] + '\nS.chatMsgCache=new Map();S.chatMsgInflight=new Map();\n' + html.match(/const CHAT_CACHE_TTL=[\s\S]*?\nfunction agoFull\(ms\)/)?.[0].replace(/\nfunction agoFull\(ms\)$/, '') + '\n' + html.match(/function agoFull\(ms\)\{[\s\S]*?\n\}/)?.[0] + '\n' + html.match(/function chatProvider\(model\)\{[^\n]*\}/)?.[0] + '\n' + html.match(/function renderChat\(\)\{[\s\S]*?\n\}/)?.[0];
const fetchSource = html.match(/function parseISOtoSec\(ts\)\{[\s\S]*?\n\}/)[0] + '\n' + html.match(/async function fetchMessages\(profileId\)\{[\s\S]*?\n\}/)[0];
assert.match(html, /S\.chatMsgInflight=new Map\(\)/);
assert.match(html, /S\.chatMsgCache\.clear\(\)/);
assert.match(html, /parseISOtoSec\(m\.timestamp\)>cut/);
assert.match(html, /now-cached\.ts<CHAT_CACHE_TTL/);
assert.ok(source && !source.startsWith('undefined'), 'chat helpers/renderChat() found');

class Element {
  constructor(cls = '') { this.className = cls; this.classList = { add: (...xs) => xs.forEach(x => { if (!this.className.split(' ').includes(x)) this.className += ' ' + x }), remove: (...xs) => { this.className = this.className.split(' ').filter(x => !xs.includes(x)).join(' ') } }; this.children = []; this.style = {}; }
  set innerHTML(value) { this.html = value; this.children = []; if (value.includes('Clear Chat')) { const b = new Element('chat-clear'); b.tagName='BUTTON';this.button=b;this.children.push(b); } if (value.includes('chat-meta')) { for (const c of ['chat-name','chat-model','chat-provider','chat-status','chat-token','chat-time','chat-log']) { const n=new Element(c);this[c]=n; } this['chat-status'].textContent='BEKERJA'; const dots=new Element('chat-dots');for(let i=0;i<3;i++)dots.appendChild(new Element('i'));this['chat-status'].appendChild(dots); } if(value.includes('chat-message')) { this['chat-message']=new Element('chat-message');this['chat-bubble']=new Element('chat-bubble'); } }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return (this.text || '') + this.children.map(x => x.textContent).join(''); }
  querySelector(selector) { return selector === '.empty' ? this.children.find(x => x.className === 'empty') || null : selector === 'button' ? this.button || null : selector === '.chat-message' ? this['chat-message'] || null : this[selector.slice(1)] || null; }
  appendChild(child) { this.children = this.children.filter(x => x !== child); this.children.push(child); child.parent = this; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(x => x !== this); }
  addEventListener() {}
}
const list = new Element();
const working = { id: 'p', name: 'profile-one', state: 'working', model: 'kr/claude-sonnet-4.5', tokens: 12345, tool: 'running task', last: Date.now() - 125000 };
const idle = { id: 'i', name: 'idle-profile', state: 'idle', model: 'ag/model', tokens: 9, last: Date.now() };
const S = { cfg: { demo: true, bridge: false, burl: '' }, agents: new Map([['p', working], ['i', idle]]), chatRows: new Map(), chatHistory: { p: Array.from({ length: 12 }, (_, i) => ({ role: i % 2 ? 'assistant' : 'user', content: 'msg-' + i, timestamp: i })) } };
const storage = new Map();
const context = { S, chatCleared: false, $: () => list, toMs: x => x || 0, chatMode: () => 'think', chatLogo: () => '<svg/>', fmt: n => String(n), localStorage: { getItem: k => storage.get(k) || null, setItem: (k,v) => storage.set(k,v), removeItem: k => storage.delete(k) }, clean: x => x, document: { createElement: () => new Element() } };
vm.createContext(context);
vm.runInContext(source, context);
context.renderChat();
const row = S.chatRows.get('p');
assert.ok(row, 'working profile has a row');
assert.equal(S.chatRows.has('i'), false, 'idle profile is filtered out');
assert.equal(row.name.textContent, 'profile-one');
assert.equal(row.model.textContent, 'Model: kr/claude-sonnet-4.5');
assert.equal(row.provider.textContent, 'Provider: kr');
assert.equal(row.token.textContent, '12345 token');
assert.equal(row.time.textContent, 'Aktif: 2 menit lalu');
assert.equal(row.status.textContent, 'BEKERJA');
assert.equal(row.status.children[0].className, 'chat-dots');
assert.equal(row.status.children[0].children.length, 3, 'typing indicator uses three dots');
assert.equal(row.log.children.length, 10, 'chat renders only the latest 10 messages');
assert.equal(row.log.children[0].className, 'chat-row user', 'user message renders as a right-side user bubble');
assert.equal(row.log.children.at(-1).className, 'chat-row assistant', 'assistant message renders as an agent bubble');
assert.ok(row.log.children[0].html.includes('chat-message user'));
assert.ok(row.log.children.at(-1).html.includes('chat-message assistant'));
assert.equal(row.activity, undefined, 'legacy activity row is not rendered');
assert.equal(list.children[0].button.tagName, 'BUTTON', 'Clear Chat button is rendered');
list.children[0].button.onclick();
assert.equal(S.chatHistory.p, undefined, 'Clear Chat clears local message history');
assert.equal(list.children.length, 2, 'Clear retains current working group and header');
assert.equal(row.log.children.length, 0, 'Clear empties visible chat');
assert.equal(storage.get('hm_chat_cleared'), '1', 'Clear state persists across refreshes');
assert.equal(context.chatProvider('ag/model'), 'ag');
assert.equal(context.chatProvider('hermes-combo'), 'custom');
assert.equal(context.chatProvider('unknown/model'), '-');
assert.equal(context.chatProvider('gemini/2.5-flash'), 'gemini');
assert.equal(context.chatProvider('glm/glm-4.6'), 'glm');
const retained = row.el;
working.tool = ''; working.tokens = 12350;
context.renderChat();
assert.equal(S.chatRows.get('p').el, retained, 'working row is retained between renders');
assert.equal(row.token.textContent, '12350 token');
working.state = 'idle'; context.renderChat();
assert.equal(S.chatRows.has('p'), false, 'profile is removed when no longer working');
assert.equal(S.chatRows.size, 0, 'only working profiles remain');
assert.equal(list.querySelector('.empty').textContent, 'Tidak ada profil yang sedang bekerja.');
console.log('PASS: working-only filter, user/assistant bubbles, latest 10 messages, Clear Chat, profile/model/provider/token/timestamp, bounce dots and empty state.');

new vm.Script(fetchSource, { filename: 'chat-fetch.js' });
vm.runInContext(fetchSource, context);
(async () => {
  const now = Date.now();
  const messages = [
    { role: 'user', content: 'before clear', timestamp: new Date(now - 20000).toISOString() },
    { role: 'assistant', content: 'after clear', timestamp: new Date(now + 1000).toISOString() },
    { role: 'user', content: 'numeric ms', timestamp: now + 2000 },
    { role: 'assistant', content: 'numeric sec', timestamp: (now + 3000) / 1000 }
  ];
  assert.equal(context.parseISOtoSec(messages[0].timestamp), Date.parse(messages[0].timestamp) / 1000);
  assert.equal(context.parseISOtoSec(now + 2000), (now + 2000) / 1000);
  assert.equal(context.parseISOtoSec((now + 3000) / 1000), (now + 3000) / 1000);
  storage.set('hm_chat_cleared_at', String(now / 1000));
  S.cfg.demo = false; S.cfg.bridge = true; S.cfg.burl = 'http://bridge';
  S.chatMsgCache = new Map(); S.chatMsgInflight = new Map();
  let calls = 0, release;
  context.fetch = () => { calls++; return new Promise(resolve => { release = () => resolve({ ok: true, json: async () => ({ messages }) }); }); };
  const first = context.fetchMessages('p');
  const second = context.fetchMessages('p');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 1, 'concurrent requests deduplicate by profile');
  release();
  const [fresh, same] = await Promise.all([first, second]);
  assert.equal(fresh, same);
  assert.deepEqual(Array.from(fresh, m => m.content), ['after clear', 'numeric ms', 'numeric sec']);
  assert.equal(S.chatHistory.p.length, 3, 'post-clear fetched messages persist locally');
  await context.fetchMessages('p');
  assert.equal(calls, 1, 'cached result suppresses requests within TTL');
  assert.equal(storage.get('hm_chat'), JSON.stringify(S.chatHistory));
  console.log('PASS: ISO clear filtering, numeric timestamp normalization, 5s cache and in-flight dedup.');
})().catch(error => { console.error(error); process.exitCode = 1; });
