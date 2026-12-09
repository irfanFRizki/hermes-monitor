const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('www/index.html', 'utf8');
const source = html.match(/function layout\(\)\{[\s\S]*?\n\}/)?.[0];
assert.ok(source, 'layout() found in www/index.html');

for (const W of [280, 390, 1280]) {
  const agents = ['android-dev', 'email', 'gas-dev', 'manajer', 'openwrt', 'rea', 'router', 'support', 'tester', 'worker', 'zeta', 'reviewer'];
  const context = { W, H: 610, S: { agents: new Map(agents.map(id => [id, { id, name: id }])) } };
  vm.createContext(context);
  vm.runInContext(`${source}; result=layout()`, context);
  const { list, pos } = context.result;
  assert.equal(list.length, 9, `width ${W}: shows at most nine agents`);
  assert.equal(list[0].id, 'reviewer', `width ${W}: prioritizes reviewer before truncation`);
  assert.ok(pos.reviewer, `width ${W}: reviewer has a canvas position`);
  assert.ok(pos.reviewer.x >= 0 && pos.reviewer.x <= W, `width ${W}: reviewer remains within canvas horizontally`);
  assert.ok(pos.reviewer.y >= 0 && pos.reviewer.y <= 610, `width ${W}: reviewer remains within canvas vertically`);
  assert.equal(new Set(list.map(a => `${pos[a.id].x},${pos[a.id].y}`)).size, 9, `width ${W}: agent positions are distinct`);
}
console.log('PASS: reviewer remains in the 9-agent layout at 280px, 390px, and 1280px; all positions are distinct and in canvas bounds.');
