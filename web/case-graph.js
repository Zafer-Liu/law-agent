/* 法晓：从案件关系回查原文；数据由登录后的图谱 API 按需提供。 */
(() => {
  'use strict';
  const base = `${location.pathname.replace(/\/[^/]*$/, '')}/api/case-graph`;
  const $ = id => document.getElementById(`cg-${id}`);
  const tab = document.getElementById('tab-button-graph');
  const NS = 'http://www.w3.org/2000/svg';
  const relationNames = { HAS_MENTION: '原文提及', OF_FEATURE: '要素类别', CITES: '裁判引用', BELONGS_TO: '所属法律',
    PARTY_IN: '诉讼角色', HAS_CAUSE: '案由标签', ADJUDICATED_BY: '审理法院', HAS_DECISION: '裁判结果' };
  const typeNames = { Case: '案件', Court: '法院', Cause: '案由', Party: '案内主体', Decision: '裁判结果',
    Law: '法律名称', Article: '法条引用', Feature: '要素词表', Mention: '原文片段' };
  let revision = 0;
  let controller = null;
  let config = null;
  let current = null;
  let nodes = new Map();

  function element(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function svgElement(tag, attrs) {
    const node = document.createElementNS(NS, tag);
    Object.entries(attrs || {}).forEach(([key, value]) => node.setAttribute(key, value));
    return node;
  }
  async function api(path, signal) {
    const res = await fetch(base + path, { signal });
    if (res.status === 401) throw new Error('请先登录，再查看案例图谱。');
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || '图谱暂不可用，请稍后重试。');
    return data;
  }
  function shortLabel(text) {
    let width = 0;
    let out = '';
    for (const char of text) {
      const next = char.codePointAt(0) > 255 ? 2 : 1;
      if (width + next > 24) return out + '…';
      out += char;
      width += next;
    }
    return out;
  }
  const group = kind => ['Case', 'RetrievalQuery'].includes(kind) ? 'case'
    : ['Party', 'Decision', 'Mention'].includes(kind) ? 'span' : 'shared';

  function describe(node) {
    $('detail-title').textContent = node.name;
    $('detail').replaceChildren();
    const list = element('dl');
    for (const [key, label] of [['kind', '节点类型'], ['case_no', '案例编号'], ['doc_type', '文书类型'],
      ['section', '文本归属'], ['identity_scope', '身份范围']]) {
      if (node[key] === undefined) continue;
      const value = key === 'kind' ? typeNames[node.kind] || node.kind
        : key === 'identity_scope' ? '本案范围，未与其他案件同名主体合并' : node[key];
      list.append(element('dt', label), element('dd', String(value)));
    }
    $('detail').append(list);
    if (node.assertion_status) $('detail').append(element('p', '此节点表示原文提及，不直接表示事实已经成立。', 'muted'));
    if (node.currency) $('detail').append(element('p', '该名称及条号来自裁判引用，具体修订版本和当前效力待核对。', 'muted'));
    if (node.text) $('detail').append(element('p', node.text, 'cg-quote'));
    const seen = new Set();
    for (const edge of current.edges) {
      if (edge.source !== node.id && edge.target !== node.id) continue;
      const e = edge.evidence;
      if (!e?.quote) continue;
      const key = `${e.case_no}:${e.field}:${e.start}`;
      if (seen.has(key)) continue;
      seen.add(key);
      const quote = element('p', '', 'cg-quote');
      quote.append(element('small', `案例 ${e.case_no} · ${e.section || '文书资料'} · ${e.field}[${e.start}:${e.end}]`),
        document.createTextNode(`…${e.quote}…`));
      $('detail').append(quote);
      if (seen.size === 5) break;
    }
    $('svg').querySelectorAll('.cg-node').forEach(n => n.classList.toggle('selected', n.dataset.id === node.id));
  }

  function render(data) {
    current = data;
    nodes = new Map(data.nodes.map(n => [n.id, n]));
    const focus = data.case;
    const direct = data.edges.filter(e => e.source === focus.id);
    const first = [...new Set(direct.map(e => e.target))];
    const second = [...new Set(data.edges.filter(e => e.source !== focus.id)
      .flatMap(e => e.target === focus.id ? [e.source] : [e.target]))].filter(id => !first.includes(id) && id !== focus.id);
    const positions = new Map([[focus.id, { x: 135, y: 350 }]]);
    const distribute = (ids, x) => ids.forEach((id, i) => positions.set(id, { x, y: 80 + (i + .5) * 540 / Math.max(1, ids.length) }));
    distribute(first, 490);
    distribute(second, 860);
    const svg = $('svg');
    svg.replaceChildren();
    const defs = svgElement('defs');
    const marker = svgElement('marker', { id: 'cg-arrow', viewBox: '0 0 10 10', refX: 9, refY: 5,
      markerWidth: 6, markerHeight: 6, orient: 'auto-start-reverse' });
    marker.append(svgElement('path', { d: 'M 0 0 L 10 5 L 0 10 z', fill: '#9ba8b5' }));
    defs.append(marker);
    svg.append(defs);
    for (const edge of data.edges) {
      const a = positions.get(edge.source);
      const b = positions.get(edge.target);
      if (!a || !b) continue;
      const flip = b.x > a.x ? 1 : -1;
      const x1 = a.x + flip * 91;
      const x2 = b.x - flip * 93;
      svg.append(svgElement('path', { d: `M ${x1} ${a.y} C ${(x1 + x2) / 2} ${a.y}, ${(x1 + x2) / 2} ${b.y}, ${x2} ${b.y}`,
        class: 'cg-link', 'marker-end': 'url(#cg-arrow)' }));
      const caption = svgElement('text', { x: (x1 + x2) / 2, y: (a.y + b.y) / 2 - 6, class: 'cg-link-text', 'text-anchor': 'middle' });
      caption.textContent = edge.type === 'PARTY_IN' ? edge.role : relationNames[edge.type] || edge.type;
      svg.append(caption);
    }
    for (const [id, position] of positions) {
      const node = nodes.get(id);
      if (!node) continue;
      const g = svgElement('g', { class: 'cg-node', transform: `translate(${position.x},${position.y})`, tabindex: 0,
        role: 'button', 'aria-label': `${typeNames[node.kind] || node.kind}：${node.name}` });
      g.dataset.id = id;
      const color = `var(--cg-${group(node.kind)})`;
      g.append(svgElement('rect', { x: -91, y: -26, width: 182, height: 52,
        rx: node.kind === 'Case' ? 0 : node.kind === 'Mention' ? 12 : 4, stroke: color, class: 'cg-node-box' }));
      g.append(svgElement('rect', { x: -85, y: -18, width: 5, height: 36, fill: color }));
      const type = svgElement('text', { x: -72, y: -9, class: 'cg-node-type' });
      type.textContent = typeNames[node.kind] || node.kind;
      const label = svgElement('text', { x: -72, y: 11 });
      label.textContent = shortLabel(node.kind === 'Article'
        ? `${node.law.replace('中华人民共和国', '')} · 第${node.article}条` : node.name);
      const title = svgElement('title');
      title.textContent = node.name;
      g.append(type, label, title);
      g.addEventListener('click', () => describe(node));
      g.addEventListener('keydown', event => {
        if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); describe(node); }
      });
      svg.append(g);
    }
    $('edge-rows').replaceChildren();
    for (const edge of data.edges) {
      const row = element('tr');
      for (const value of [nodes.get(edge.source)?.name, relationNames[edge.type] || edge.type, nodes.get(edge.target)?.name]) {
        row.append(element('td', value || '未显示节点'));
      }
      $('edge-rows').append(row);
    }
    $('workspace').hidden = false;
    $('relations').hidden = false;
    $('status').textContent = `案例 ${data.case_no} · 当前 ${data.nodes.length} 个节点、${data.edges.length} 条关系${data.truncated ? '（已限制局部展示数量）' : ''}。点击节点回查原文。`;
    $('related-results').replaceChildren();
    $('related').disabled = false;
    describe(focus);
  }

  async function load() {
    const number = Number($('number').value);
    if (!Number.isInteger(number) || number < 1 || number > 1000) {
      $('status').textContent = '请输入 1 至 1000 的案例编号。';
      return;
    }
    const epoch = ++revision;
    controller?.abort();
    controller = new AbortController();
    const signal = controller.signal;
    $('status').textContent = '正在读取案件关系…';
    $('related').disabled = true;
    $('workspace').setAttribute('aria-busy', 'true');
    try {
      if (!config?.ready) {
        config = await api('/config', signal);
        if (epoch !== revision) return;
        if (!config.ready) throw new Error('图谱尚未导入，请稍后再试。');
        $('overview').textContent = `${config.case_count.toLocaleString()} 份案例 · ${config.node_count.toLocaleString()} 个节点 · ${config.edge_count.toLocaleString()} 条关系`;
      }
      const data = await api(`/neighborhood?case_no=${number}&facet=${encodeURIComponent($('facet').value)}`, signal);
      if (epoch === revision) render(data);
    } catch (error) {
      if (epoch === revision && error.name !== 'AbortError') {
        current = null;
        $('status').textContent = error.message;
        $('workspace').hidden = true;
        $('relations').hidden = true;
        $('related-results').replaceChildren();
      }
    } finally {
      if (epoch === revision) $('workspace').setAttribute('aria-busy', 'false');
    }
  }
  $('form').addEventListener('submit', event => { event.preventDefault(); load(); });
  $('facet').addEventListener('change', load);
  document.querySelectorAll('[data-graph-case]').forEach(button => button.addEventListener('click', () => {
    $('number').value = button.dataset.graphCase;
    load();
  }));
  tab.addEventListener('click', () => { if (!current || !config) load(); });
  window.addEventListener('auth:changed', () => {
    revision += 1;
    controller?.abort();
    config = current = null;
    nodes = new Map();
    $('svg').replaceChildren();
    $('detail').replaceChildren();
    $('workspace').hidden = true;
    $('relations').hidden = true;
    $('related-results').replaceChildren();
    $('related').disabled = true;
    $('overview').textContent = '';
    if (tab.getAttribute('aria-selected') === 'true') load();
  });
  window.addEventListener('case-graph:open', event => {
    const number = Number(event.detail?.caseNo);
    if (!Number.isInteger(number) || number < 1 || number > 1000) return;
    $('number').value = number;
    const wasLoaded = Boolean(current && config);
    tab.click();
    if (wasLoaded) load();
  });
  $('related').addEventListener('click', async () => {
    if (!current) return;
    const epoch = revision;
    $('related').disabled = true;
    try {
      const response = await api(`/related?case_no=${current.case_no}`, controller?.signal);
      if (epoch !== revision) return;
      const list = element('ul', '', 'cg-related-list');
      for (const hit of response.matches) {
        const item = element('li');
        const button = element('button', hit.name || `案例 ${hit.case_no}`, 'text-btn');
        button.type = 'button';
        button.addEventListener('click', () => { $('number').value = hit.case_no; load(); });
        item.append(button, element('p', `共同引用 ${hit.shared_count} 条 · ${hit.shared_articles.join('；')}`, 'muted'));
        list.append(item);
      }
      $('related-results').replaceChildren(response.matches.length ? list
        : element('p', '暂未找到共同引用法条的其他案件。', 'muted'));
    } catch (error) {
      if (epoch === revision && error.name !== 'AbortError') $('related-results').replaceChildren(element('p', error.message, 'muted'));
    } finally {
      if (epoch === revision) $('related').disabled = false;
    }
  });
})();
