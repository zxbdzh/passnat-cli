const params = new URLSearchParams(location.search);
const invite = params.get('invite');
const connection = document.querySelector('#connection');
const feedback = document.querySelector('#feedback');
const hang = document.querySelector('#hang');
let phone = null;
let ornament = 'star';
let wish = '圣诞快乐';

async function post(path, data) {
  const response = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Tree-Demo': '1'}, body: JSON.stringify(data)});
  const value = await response.json();
  if (!response.ok) throw Error(value.error || '连接失败');
  return value;
}

function select(group, value, key) {
  document.querySelectorAll(`[data-${key}]`).forEach(button => button.classList.toggle('selected', button.dataset[key] === value));
  if (key === 'ornament') ornament = value;
  if (key === 'wish') wish = value;
}

document.querySelectorAll('[data-ornament]').forEach(button => button.addEventListener('click', () => select('ornament', button.dataset.ornament, 'ornament')));
document.querySelectorAll('[data-wish]').forEach(button => button.addEventListener('click', () => select('wish', button.dataset.wish, 'wish')));

async function pair() {
  if (!invite) throw Error('缺少一次性邀请码');
  const value = await post('/api/pair', {invite});
  phone = value.phone;
  connection.textContent = '已连接';
  connection.classList.add('good');
  feedback.textContent = '选好后，点一下就会同步。';
}

hang.addEventListener('click', async () => {
  hang.disabled = true;
  try {
    await post('/api/update', {phone, ornament, wish});
    feedback.textContent = '已挂上！电脑上的树亮起来了。';
    feedback.classList.add('good');
  } catch (error) {
    feedback.textContent = error.message;
  } finally {
    hang.disabled = false;
  }
});

pair().catch(error => {
  connection.textContent = '连接失败';
  feedback.textContent = error.message;
  hang.disabled = true;
});
