import {createServer} from 'node:http';
import {randomBytes, randomInt} from 'node:crypto';
import {readFile} from 'node:fs/promises';
import {networkInterfaces} from 'node:os';
import {fileURLToPath} from 'node:url';
import {dirname, extname, join, resolve} from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const publicDir = join(here, 'public');
const ttlMs = 30 * 60 * 1000;
const inviteWindowMs = 5 * 60 * 1000;
const inviteAttemptsPerWindow = 10;
const ornaments = new Set(['star', 'bell', 'candy']);
const wishes = new Set(['圣诞快乐', '好事发生', '今晚不加班']);
const mime = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8'
};

const token = () => randomBytes(18).toString('hex');
const invite = () => String(randomInt(100000, 1000000));
const privateIPv4 = value => /^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(value);

function send(res, status, content, headers = {}) {
  res.writeHead(status, {'Cache-Control': 'no-store', ...headers});
  res.end(content);
}

function json(res, status, value) {
  send(res, status, JSON.stringify(value), {'Content-Type': 'application/json; charset=utf-8'});
}

async function readBody(req, limit = 2048) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > limit) return {error: 413};
    chunks.push(chunk);
  }
  try {
    const value = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    return value && typeof value === 'object' && !Array.isArray(value) ? value : {error: 400};
  } catch {
    return {error: 400};
  }
}

async function readAsset(kind, pathname) {
  const rootFile = kind === 'stage' ? 'stage.html' : 'phone.html';
  const requested = pathname === '/' ? rootFile : pathname.slice(1);
  const allowed = kind === 'stage'
    ? new Set(['stage.html', 'stage.js', 'styles.css'])
    : new Set(['phone.html', 'phone.js', 'styles.css']);
  if (!allowed.has(requested)) return null;
  return readFile(join(publicDir, requested)).catch(() => null);
}

export function createTreeServers({stageHost = '127.0.0.1', phoneHost = '127.0.0.1', now = Date.now} = {}) {
  const rooms = new Map();
  const invites = new Map();
  const phones = new Map();
  const failedInvites = new Map();

  const closeRoom = room => {
    rooms.delete(room.screen);
    invites.delete(room.invite);
    if (room.phone) phones.delete(room.phone);
    for (const watcher of room.watchers) watcher.end();
    room.watchers.clear();
  };

  const sweep = () => {
    for (const room of rooms.values()) if (now() >= room.until) closeRoom(room);
    for (const [ip, record] of failedInvites) if (now() - record.startedAt >= inviteWindowMs) failedInvites.delete(ip);
  };
  const timer = setInterval(sweep, 15000);
  timer.unref();

  const stateOf = room => ({...room.state, expiresAt: room.until});
  const publish = (room, event = 'state') => {
    const message = `event: ${event}\ndata: ${JSON.stringify(stateOf(room))}\n\n`;
    for (const watcher of [...room.watchers]) {
      try { watcher.write(message); } catch { room.watchers.delete(watcher); }
    }
  };

  function newRoom() {
    const screen = token();
    let code = invite();
    while (invites.has(code)) code = invite();
    const room = {
      screen,
      invite: code,
      phone: null,
      until: now() + ttlMs,
      watchers: new Set(),
      state: {paired: false, ornament: 'star', wish: '圣诞快乐', count: 0, updatedAt: now()}
    };
    rooms.set(screen, room);
    invites.set(code, room);
    return room;
  }

  async function route(kind, req, res) {
    const url = new URL(req.url, `http://${req.headers.host || 'localhost'}`);
    res.setHeader('X-Content-Type-Options', 'nosniff');
    res.setHeader('Referrer-Policy', 'no-referrer');
    res.setHeader('Content-Security-Policy', "default-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'");

    if (req.method === 'GET' && url.pathname === '/api/events' && kind === 'stage') {
      const room = rooms.get(url.searchParams.get('screen'));
      if (!room || room.until <= now()) return json(res, 410, {error: '场景已结束'});
      res.writeHead(200, {'Cache-Control': 'no-store', 'Content-Type': 'text/event-stream; charset=utf-8', 'X-Accel-Buffering': 'no'});
      room.watchers.add(res);
      res.write(`retry: 1000\nevent: state\ndata: ${JSON.stringify(stateOf(room))}\n\n`);
      res.on('close', () => room.watchers.delete(res));
      return;
    }

    if (req.method === 'GET') {
      const file = await readAsset(kind, url.pathname);
      if (!file) return send(res, 404, 'Not found');
      return send(res, 200, file, {'Content-Type': mime[extname(url.pathname)] || 'text/html; charset=utf-8'});
    }

    if (req.method !== 'POST' || req.headers['x-tree-demo'] !== '1') return json(res, 404, {error: 'Not found'});
    const input = await readBody(req);
    if (input.error) return json(res, input.error, {error: input.error === 413 ? '请求过大' : '请求格式错误'});
    const time = now();

    if (kind === 'stage' && url.pathname === '/api/create') {
      const room = newRoom();
      return json(res, 201, {
        screen: room.screen,
        invite: room.invite,
        phoneUrl: `http://${phoneHost}:${phone.address()?.port || 8798}/?invite=${room.invite}`
      });
    }

    if (kind === 'stage' && url.pathname === '/api/close') {
      const room = rooms.get(input.screen);
      if (!room) return json(res, 410, {error: '场景已结束'});
      closeRoom(room);
      return json(res, 200, {closed: true});
    }

    if (kind === 'phone' && url.pathname === '/api/pair') {
      const ip = req.socket.remoteAddress || 'unknown';
      const attempts = failedInvites.get(ip);
      if (attempts && time - attempts.startedAt < inviteWindowMs && attempts.count >= inviteAttemptsPerWindow) {
        return json(res, 429, {error: '尝试次数过多，请稍后再试'});
      }
      const room = invites.get(input.invite);
      if (!room || room.until <= time) {
        const current = attempts && time - attempts.startedAt < inviteWindowMs ? attempts : {startedAt: time, count: 0};
        current.count += 1;
        failedInvites.set(ip, current);
        return json(res, 410, {error: '邀请码已失效'});
      }
      if (room.phone) return json(res, 409, {error: '这场已经连接过手机'});
      failedInvites.delete(ip);
      invites.delete(room.invite);
      room.phone = token();
      phones.set(room.phone, room);
      room.until = time + ttlMs;
      room.state.paired = true;
      room.state.updatedAt = time;
      publish(room, 'paired');
      return json(res, 200, {phone: room.phone, state: stateOf(room)});
    }

    if (kind === 'phone' && url.pathname === '/api/update') {
      const room = phones.get(input.phone);
      if (!room || room.until <= time) return json(res, 410, {error: '连接已结束'});
      if (!ornaments.has(input.ornament) || !wishes.has(input.wish)) return json(res, 400, {error: '装饰或祝福不在允许范围'});
      room.until = time + ttlMs;
      room.state = {...room.state, ornament: input.ornament, wish: input.wish, count: room.state.count + 1, updatedAt: time};
      publish(room, 'update');
      return json(res, 200, stateOf(room));
    }

    return json(res, 404, {error: 'Not found'});
  }

  const stage = createServer((req, res) => route('stage', req, res));
  const phone = createServer((req, res) => route('phone', req, res));
  stage.on('close', () => clearInterval(timer));
  phone.on('close', () => clearInterval(timer));
  return {stage, phone, rooms, invites, phones, stageHost, phoneHost};
}

function localIPv4() {
  return Object.values(networkInterfaces()).flat().find(item => item?.family === 'IPv4' && privateIPv4(item.address))?.address;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const lan = process.argv[2] === '--lan' ? process.argv[3] : null;
  if (process.argv[2] === '--lan' && (!lan || !privateIPv4(lan))) {
    console.error(`请提供可信 Wi-Fi 的私有 IPv4，例如：node server.mjs --lan ${localIPv4() || '192.168.1.20'}`);
    process.exitCode = 2;
  } else {
    const host = lan || '127.0.0.1';
    const {stage, phone} = createTreeServers({phoneHost: host});
    phone.listen(8798, host, () => {
      stage.listen(8797, '127.0.0.1', () => {
        console.log(`电脑端 http://127.0.0.1:8797/ · 手机端 http://${host}:8798/`);
        console.log(lan ? '手机端仅绑定指定私有网卡；请只在可信 Wi-Fi 使用。' : '当前仅本机可访问；要同网手机请显式使用 --lan。');
      });
    });
    for (const server of [stage, phone]) server.on('error', error => {
      console.error('启动失败：' + error.message);
      process.exitCode = 1;
    });
  }
}
