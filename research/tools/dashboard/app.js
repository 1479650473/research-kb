'use strict';
const byId = id => document.getElementById(id);
const el = (tag, text, cls) => {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
};
let current;
function docLink(path) {
  const link = el('a', path);
  link.href = '/report?path=' + encodeURIComponent(path);
  link.target = '_blank';
  link.rel = 'noopener';
  return link;
}
function ledger() {
  if (!current) return;
  const expanded = new Set([...byId('experiments').querySelectorAll('details[open]')].map(item => item.dataset.id));
  const query = byId('search').value.trim().toLowerCase();
  const gap = byId('gap').value;
  const rows = current.experiments.filter(e =>
    (e.id + ' ' + e.title).toLowerCase().includes(query) &&
    (!byId('line').value || byId('line').value === e.line) && (!gap || !e[gap]));
  byId('found').textContent = '匹配 ' + rows.length + ' 项';
  byId('experiments').replaceChildren(...rows.map(e => {
    const item = el('details', null, 'item');
    item.dataset.id = e.id;
    item.open = expanded.has(e.id);
    const summary = el('summary');
    summary.append(el('strong', e.id), e.title);
    item.append(summary, el('p', [e.date || '日期未知', e.line, e.result || '结果类型待登记',
      '登记产物 ' + e.artifacts + ' 份', e.identity ? '已登记运行身份' : '缺运行身份'].join(' · ')),
      el('p', '关联结论　' + (e.claims.join('、') || '暂无')), el('p', '复现记录　' + (e.replay || '待补')),
      ...e.docs.map(docLink));
    return item;
  }));
}
function render(data) {
  current = data;
  byId('metrics').replaceChildren(...[['已登记实验', data.counts.experiments], ['科研结论', data.counts.claims],
    ['已知问题', data.counts.issues], ['待核报告编号', data.checks.some(c => c.name === '报告盘点') ? '—' : data.pending.length]].map(([name, val]) => {
    const card = el('div', null, 'metric');
    card.append(el('span', name), el('strong', val)); return card;
  }));
  byId('checks').replaceChildren(...data.checks.map(c => {
    const entry = el('div', null, 'check'), head = el('div', null, 'checkhead');
    head.append(el('b', c.name), el('span', c.label, 'badge' + (c.ok ? '' : ' warn')));
    entry.append(head, el('p', c.detail));
    if (!c.ok && c.action) entry.append(el('div', c.action, 'cmd'));
    return entry;
  }));
  const strip = el('div', null, 'timeline');
  const notes = [];
  data.weeks.forEach(w => {
    const week = el('div', null, 'week' + (w.state === '通过' ? ' good' : ''));
    week.append(el('small', w.date.slice(5) + ' 起'), el('b', w.state)); strip.append(week);
    for (const r of w.records) notes.push(el('p', r.date + '　' + r.review_note));
  });
  byId('weeks').replaceChildren(el('b', '连续通过 ' + data.streak + ' / 4 周'), strip, ...notes);
  byId('plan').replaceChildren(el('b', data.plan.phase + ' · 已完成 ' + (data.plan.counts.done || 0) + ' 项'),
    el('p', '计划更新于 ' + data.plan.updated), ...data.plan.active.map(([id,title,status]) =>
      el('div', (status === 'blocked' ? '阻塞' : '进行中') + '　' + id + '　' + title, 'planrow')));
  const selected = byId('line').value;
  byId('line').replaceChildren(new Option('全部研究线',''), ...[...new Set(data.experiments.map(e=>e.line).filter(Boolean))].sort().map(s=>new Option(s,s)));
  byId('line').value = selected;
  byId('pending').replaceChildren(...data.pending.map(p => {
    const row = el('div', null, 'item'); row.append(el('strong',p.id), ...p.docs.map(docLink)); return row;
  }));
  if (!data.pending.length) byId('pending').append(el('p', data.checks.some(c => c.name === '报告盘点') ? '盘点失败，请查看系统检查。' : '本次盘点未发现待核报告。'));
  ledger();
}
async function get(path) {
  const response = await fetch(path, {cache:'no-store'});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || String(response.status));
  return data;
}
async function refresh() {
  const btn = byId('refresh');
  if (btn.disabled) return;
  btn.disabled = true; btn.textContent = '读取中…';
  try {
    const data = await get('/api/status');
    render(data);
    byId('stamp').textContent = '最近读取 ' + new Date(data.time).toLocaleString('zh-CN', {hour12:false}) + ' · 每分钟刷新';
  } catch (error) {
    byId('stamp').textContent = '读取失败　' + error.message + (current ? ' · 显示上次数据 ' + current.time : '');
  } finally { btn.disabled = false; btn.textContent = '刷新数据'; }
}
document.querySelectorAll('nav button').forEach(button=>button.onclick=()=>{
  for (const tab of document.querySelectorAll('nav button')) {
    byId(tab.dataset.page).hidden = tab !== button;
    tab.setAttribute('aria-pressed', String(tab === button));
  }
});
byId('refresh').onclick = refresh;
byId('search').oninput = ledger;
byId('gap').onchange = byId('line').onchange = ledger;
byId('probe').onclick = async () => {
  byId('probe').disabled = true; byId('probeResult').textContent = '正在握手并查询…';
  try {
    const p = await get('/api/probe');
    byId('probeResult').textContent = '连接成功 · ' + (p.mode.includes('fallback') ? '已回退到注册表' : p.mode) +
      ' · 匹配 ' + p.counts.matches + ' 项，原文 ' + p.counts.documents + ' 项 · ' + new Date().toLocaleTimeString();
  } catch (error) { byId('probeResult').textContent = '测试失败　' + error.message; }
  finally { byId('probe').disabled = false; }
};
refresh();
setInterval(()=>{ if (!document.hidden) refresh(); }, 60000);
