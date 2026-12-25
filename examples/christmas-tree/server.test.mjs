import test from 'node:test';
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {createTreeServers} from './server.mjs';

async function open(server, host = '127.0.0.1') {
  server.listen(0, host);
  await once(server, 'listening');
  return server.address().port;
}

async function post(base, path, data, expected = 200) {
  const response = await fetch(base + path, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Tree-Demo': '1'}, body: JSON.stringify(data)});
  assert.equal(response.status, expected, path);
  return response.json();
}

test('一次性配对后，手机选择会同步到电脑房间', async t => {
  const app = createTreeServers();
  const stagePort = await open(app.stage);
  const phonePort = await open(app.phone);
  t.after(() => {app.stage.close(); app.phone.close();});
  const stage = `http://127.0.0.1:${stagePort}`;
  const phone = `http://127.0.0.1:${phonePort}`;

  const created = await post(stage, '/api/create', {}, 201);
  assert.match(created.invite, /^\d{6}$/);
  const phoneUrl = new URL(created.phoneUrl);
  assert.equal(phoneUrl.port, String(phonePort));
  assert.equal(phoneUrl.searchParams.get('invite'), created.invite);
  const paired = await post(phone, '/api/pair', {invite: created.invite});
  assert.equal(paired.state.paired, true);
  await post(phone, '/api/pair', {invite: created.invite}, 410);
  const updated = await post(phone, '/api/update', {phone: paired.phone, ornament: 'bell', wish: '今晚不加班'});
  assert.equal(updated.count, 1);
  assert.equal(updated.ornament, 'bell');
  assert.equal(updated.wish, '今晚不加班');
  await post(phone, '/api/update', {phone: paired.phone, ornament: 'unknown', wish: '今晚不加班'}, 400);
  await post(stage, '/api/close', {screen: created.screen});
  await post(phone, '/api/update', {phone: paired.phone, ornament: 'star', wish: '圣诞快乐'}, 410);
});

test('两端页面隔离，错误请求和暴露服务端脚本会被拒绝', async t => {
  const app = createTreeServers();
  const stagePort = await open(app.stage);
  const phonePort = await open(app.phone);
  t.after(() => {app.stage.close(); app.phone.close();});
  const stage = `http://127.0.0.1:${stagePort}`;
  const phone = `http://127.0.0.1:${phonePort}`;
  assert.match(await (await fetch(stage + '/')).text(), /电脑端/);
  assert.match(await (await fetch(phone + '/')).text(), /手机端/);
  assert.equal((await fetch(stage + '/server.mjs')).status, 404);
  assert.equal((await fetch(phone + '/stage.html')).status, 404);
  assert.equal((await fetch(stage + '/api/create', {method: 'POST', body: '{}'})).status, 404);
});

test('错误邀请码在限定次数后会被暂时限流', async t => {
  const app = createTreeServers();
  const port = await open(app.phone);
  t.after(() => app.phone.close());
  const phone = `http://127.0.0.1:${port}`;
  for (let attempt = 0; attempt < 10; attempt += 1) {
    await post(phone, '/api/pair', {invite: '000000'}, 410);
  }
  await post(phone, '/api/pair', {invite: '000000'}, 429);
});
