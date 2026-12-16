/* Document history comparison. All document text is inserted as text nodes. */
const diffEl = (id) => document.getElementById(id);
const diffDialog = diffEl('versionDiffDialog');
let diffContext = null;
let diffRows = [];
let diffChanges = [];
let diffIndex = -1;
let diffLimit = 150;
let diffRequest = 0;
let diffFirst = false;
let diffTrigger = null;

function diffNode(tag, text, className = '') {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function diffVersionLabel(v) {
  const date = v.created_at ? new Date(v.created_at) : null;
  return ['v' + v.version, date && !Number.isNaN(date.getTime()) ? date.toLocaleString('pt-BR') : v.created_at, v.author].filter(Boolean).join(' · ');
}

function diffBase() {
  const c = diffContext;
  return `/api/v1/empresas/${c.company}/documentos/${encodeURIComponent(c.area)}/${encodeURIComponent(c.categoria)}/${encodeURIComponent(c.slug)}`;
}

function openVersionDiff(version) {
  if (!editingDocumentContext) return;
  diffContext = { ...editingDocumentContext, company: state.companyId };
  diffTrigger = document.activeElement;
  const versions = [...editingHistoryVersions].sort((a, b) => compareVersions(a.version, b.version));
  const index = versions.findIndex(v => normalizeVersion(v.version) === normalizeVersion(version));
  if (index < 0) return;
  for (const id of ['diffSource', 'diffTarget']) {
    const select = diffEl(id);
    select.replaceChildren(...versions.map(v => new Option(diffVersionLabel(v), v.version)));
  }
  diffEl('diffSource').value = versions[Math.max(0, index - 1)].version;
  diffEl('diffTarget').value = version;
  diffEl('diffTitle').textContent = diffContext.title || diffContext.slug;
  diffEl('diffMode').value = 'unified';
  diffFirst = index === 0;
  setTimelineActiveVersion(version);
  diffDialog.showModal();
  loadVersionDiff();
}

function diffNavigation() {
  diffEl('diffPosition').textContent = diffChanges.length ? `${diffIndex + 1} de ${diffChanges.length}` : '0 alterações';
  diffEl('diffPrev').disabled = diffIndex <= 0;
  diffEl('diffNext').disabled = !diffChanges.length || diffIndex >= diffChanges.length - 1;
}

function diffParts(parts, type) {
  const span = diffNode('span');
  for (const part of parts || []) {
    span.append(diffNode(part.changed ? 'mark' : 'span', part.text, part.changed ? 'diff-word ' + type : ''));
  }
  return span;
}

function diffCell(row, side) {
  const cell = diffNode('div', null, 'diff-cell');
  const line = side === 'old' ? row.old_line : row.new_line;
  cell.append(diffNode('span', line ?? '', 'diff-line'));
  const sign = row.type === 'equal' || line == null ? ' ' : side === 'old' ? '−' : '+';
  cell.append(diffNode('span', sign, 'diff-sign'), diffParts(row[side], side));
  if (line != null && row.type !== 'equal') cell.classList.add(side === 'old' ? 'diff-old' : 'diff-new');
  return cell;
}

function diffRowNode(row, index) {
  const wrapper = diffNode('div', null, 'diff-row');
  wrapper.dataset.row = index;
  if (diffEl('diffMode').value === 'split') {
    wrapper.classList.add('diff-split');
    wrapper.append(diffCell(row, 'old'), diffCell(row, 'new'));
  } else if (row.type === 'equal') {
    wrapper.append(diffCell(row, 'new'));
  } else {
    if (row.old_line != null) wrapper.append(diffCell(row, 'old'));
    if (row.new_line != null) wrapper.append(diffCell(row, 'new'));
  }
  return wrapper;
}

function renderDiffRows() {
  const content = diffEl('diffContent');
  content.replaceChildren();
  const fragment = document.createDocumentFragment();
  let i = 0;
  while (i < Math.min(diffLimit, diffRows.length)) {
    if (diffRows[i].type === 'equal') {
      let end = i + 1;
      while (end < Math.min(diffLimit, diffRows.length) && diffRows[end].type === 'equal') end++;
      if (end - i > 6) {
        const details = diffNode('details', null, 'diff-unchanged');
        details.append(diffNode('summary', `Expandir ${end - i} trechos inalterados`));
        for (; i < end; i++) details.append(diffRowNode(diffRows[i], i));
        fragment.append(details);
        continue;
      }
    }
    fragment.append(diffRowNode(diffRows[i], i));
    i++;
  }
  content.append(fragment);
  diffEl('diffMore').hidden = diffLimit >= diffRows.length;
  diffNavigation();
}

function goToDiff(index) {
  if (index < 0 || index >= diffChanges.length) return;
  diffIndex = index;
  const rowIndex = diffChanges[index];
  if (rowIndex >= diffLimit) {
    diffLimit = Math.ceil((rowIndex + 1) / 150) * 150;
    renderDiffRows();
  }
  const content = diffEl('diffContent');
  content.querySelectorAll('.diff-current').forEach(n => n.classList.remove('diff-current'));
  const row = content.querySelector(`[data-row="${rowIndex}"]`);
  if (row) {
    row.classList.add('diff-current');
    row.scrollIntoView({ block: 'nearest' });
  }
  diffNavigation();
}

async function loadVersionDiff() {
  const request = ++diffRequest;
  const source = diffEl('diffSource').value;
  const target = diffEl('diffTarget').value;
  diffRows = []; diffChanges = []; diffIndex = -1; diffLimit = 150;
  diffEl('diffContent').replaceChildren();
  diffEl('diffSummary').replaceChildren();
  diffEl('diffMore').hidden = true;
  diffNavigation();
  diffEl('diffStatus').textContent = 'Carregando versões…';
  diffEl('diffEdit').disabled = false;
  try {
    if (diffFirst) {
      const data = await apiFetch(diffBase() + '/conteudo?version=' + encodeURIComponent(target));
      if (request !== diffRequest || !diffDialog.open) return;
      diffEl('diffStatus').textContent = 'Não existe versão anterior. Conteúdo da primeira versão.';
      diffEl('diffContent').append(diffNode('pre', data.content || 'Esta versão não contém texto extraível.', 'diff-preview'));
      return;
    }
    const data = await apiFetch(diffBase() + '/comparacao?' + new URLSearchParams({ origem: source, destino: target }));
    if (request !== diffRequest || !diffDialog.open) return;
    diffRows = data.rows;
    diffChanges = diffRows.flatMap((row, i) => row.type === 'equal' ? [] : [i]);
    diffEl('diffStatus').textContent = diffChanges.length ? 'Comparação textual dos parágrafos.' : 'Nenhuma alteração textual identificada entre as versões.';
    const c = data.counts;
    const meter = diffNode('progress');
    meter.max = 100;
    meter.value = data.extent;
    meter.setAttribute('aria-label', 'Proporção de trechos com mudanças');
    diffEl('diffSummary').append(
      diffNode('span', `+ ${c.added} incluídos`, 'diff-new'),
      diffNode('span', `− ${c.removed} excluídos`, 'diff-old'),
      diffNode('span', `~ ${c.changed} alterados`),
      diffNode('span', `${data.extent}% dos trechos com mudanças`), meter
    );
    renderDiffRows();
    if (diffChanges.length) goToDiff(0);
  } catch (error) {
    if (request === diffRequest) diffEl('diffStatus').textContent = 'Não foi possível comparar as versões. ' + error.message;
  }
}

for (const id of ['diffSource', 'diffTarget']) {
  diffEl(id).addEventListener('change', () => { diffFirst = false; loadVersionDiff(); });
}
diffEl('diffMode').addEventListener('change', () => {
  if (diffRows.length) { renderDiffRows(); if (diffIndex >= 0) goToDiff(diffIndex); }
});
diffEl('diffPrev').addEventListener('click', () => goToDiff(diffIndex - 1));
diffEl('diffNext').addEventListener('click', () => goToDiff(diffIndex + 1));
diffEl('diffMore').addEventListener('click', () => { diffLimit += 150; renderDiffRows(); });
diffEl('diffClose').addEventListener('click', () => diffDialog.close());
diffDialog.addEventListener('close', () => { diffRequest++; diffTrigger?.focus(); });
diffEl('diffEdit').addEventListener('click', () => {
  const version = diffEl('diffTarget').value;
  diffDialog.close();
  loadVersionForEdit(version);
});
