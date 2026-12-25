const start = document.querySelector('#start');
const close = document.querySelector('#close');
const inviteCard = document.querySelector('#invite-card');
const inviteCode = document.querySelector('#invite-code');
const phoneUrl = document.querySelector('#phone-url');
const pairState = document.querySelector('#pair-state');
const result = document.querySelector('#result');
const wish = document.querySelector('#wish');
const ornamentName = document.querySelector('#ornament-name');
const treeWrap = document.querySelector('.tree-wrap');
const names = {star: '金色星星', bell: '红色铃铛', candy: '蓝色糖果'};
let screen = null;
let stream = null;

async function api(path, data) {
  const response = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Tree-Demo': '1'}, body: JSON.stringify(data)});
  const value = await response.json();
  if (!response.ok) throw Error(value.error || '请求失败');
  return value;
}

function render(state) {
  treeWrap.classList.toggle('is-lit', state.count > 0);
  wish.textContent = state.wish;
  ornamentName.textContent = names[state.ornament] || state.ornament;
  result.hidden = !state.paired || state.count === 0;
  if (state.paired) pairState.textContent = state.count ? '已同步：手机刚刚挂上装饰' : '手机已连接，等它选一个祝福…';
}

start.addEventListener('click', async () => {
  start.disabled = true;
  try {
    const value = await api('/api/create', {});
    screen = value.screen;
    inviteCode.textContent = value.invite;
    phoneUrl.textContent = value.phoneUrl;
    inviteCard.hidden = false;
    close.hidden = false;
    start.hidden = true;
    stream = new EventSource('/api/events?screen=' + encodeURIComponent(screen));
    stream.addEventListener('state', event => render(JSON.parse(event.data)));
    stream.addEventListener('paired', event => render(JSON.parse(event.data)));
    stream.addEventListener('update', event => render(JSON.parse(event.data)));
  } catch (error) {
    start.disabled = false;
    pairState.textContent = error.message;
  }
});

close.addEventListener('click', async () => {
  if (!screen) return;
  try { await api('/api/close', {screen}); } finally {
    stream?.close();
    close.hidden = true;
    inviteCard.hidden = true;
    result.hidden = true;
    start.hidden = false;
    start.disabled = false;
    screen = null;
    treeWrap.classList.remove('is-lit');
    pairState.textContent = '等待手机连接…';
  }
});
