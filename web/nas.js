'use strict';

/* ── NAS 存储 ───────────────────────────────────────────────────────── */

const NAS_PROTOCOL = { webdav: 'WebDAV', smb: 'SMB', ftp: 'FTP' };
const NAS_DEFAULT_PORT = { webdav: 5005, smb: 445, ftp: 21 };
const NAS_ARCHIVE = /\.rar$/i;
const NAS_ARCHIVE_PART = /\.part\d+\.rar$/i;
const NAS_PACKAGE = /\.(?:f?pkg)$/i;
const NAS_CHEAT = /\.zip$/i;
const NAS_CHEAT_NAME = /金手指|cheat|trainer/i;
const NAS_INSTALL_LIMIT = 50;
const NAS_EXTRACT_LIMIT = 20;
const nasJobsActive = () => nasJobs.some((job) => ['queued', 'scanning', 'running'].includes(job.state));
const nasActive = () => nas.connections.find((item) => item.id === nas.activeId) || null;
const isNasPackage = (entry) => Boolean(entry && !entry.dir && !isAppleDouble(entry.name) && NAS_PACKAGE.test(entry.name));
const isNasCheat = (entry) => Boolean(entry && !entry.dir && !isAppleDouble(entry.name) && NAS_CHEAT.test(entry.name) && NAS_CHEAT_NAME.test(entry.name));
const isNasArchive = (entry) => Boolean(entry && !entry.dir && !isAppleDouble(entry.name) && NAS_ARCHIVE.test(entry.name));
const nasArchiveGroupKey = (name) => String(name || '').replace(NAS_ARCHIVE_PART, '').replace(NAS_ARCHIVE, '').toLowerCase();
const nasInstall = { busy: false, nasId: '', nasName: '', host: '', items: [], ignored: 0, clearSelection: false };

function mergeNasJobs(incoming) {
  const list = (Array.isArray(incoming) ? incoming : [incoming]).filter((job) => job && job.id);
  if (!list.length) return;
  const ids = new Set(list.map((job) => job.id));
  const kept = nasJobs.filter((job) => !ids.has(job.id));
  const active = kept.filter((job) => XFER_ACTIVE.has(job.state));
  const finished = kept.filter((job) => !XFER_ACTIVE.has(job.state));
  const addedActive = list.filter((job) => XFER_ACTIVE.has(job.state));
  const addedFinished = list.filter((job) => !XFER_ACTIVE.has(job.state));
  nasJobs = [...active, ...addedActive, ...addedFinished, ...finished];
}

function setFilesMode(mode) {
  files.mode = mode === 'nas' ? 'nas' : 'ps5';
  $('files-ps5-pane').hidden = files.mode !== 'ps5';
  $('files-nas-pane').hidden = files.mode !== 'nas';
  renderFilesVolumes();
  updateFilesControls();
}

function resetNasPanel() {
  if (typeof nasExtractAbort !== 'undefined' && nasExtractAbort) {
    try { nasExtractAbort.abort(); } catch { /* ignore */ }
    nasExtractAbort = null;
  }
  if (typeof nasJobActions !== 'undefined') nasJobActions.clear();
  Object.assign(nas, { loaded: false, connections: [], activeId: '', path: '/', entries: [], loading: false, error: '', editing: null, busy: false, opBusy: false, menuTarget: null, menuTrigger: null, writeRefreshTries: 0 });
  Object.assign(nasInstall, { busy: false, nasId: '', nasName: '', host: '', items: [], ignored: 0, clearSelection: false });
  nas.selected.clear();
  clearTimeout(nasWriteRefreshTimer);
  files.mode = 'ps5';
  if ($('nas-list')) $('nas-list').replaceChildren();
  if ($('nas-body')) $('nas-body').replaceChildren();
}

let nasWriteRefreshTimer = null;

function scheduleNasWriteRefresh() {
  clearTimeout(nasWriteRefreshTimer);
  const pending = (nas.connections || []).some((item) => !item.write_checked);
  if (!pending) {
    nas.writeRefreshTries = 0;
    return;
  }
  if ((nas.writeRefreshTries || 0) >= 5) return;
  nas.writeRefreshTries = (nas.writeRefreshTries || 0) + 1;
  nasWriteRefreshTimer = setTimeout(() => {
    if (authenticated) refreshNas();
  }, 2000);
}

let nasRefreshPromise = null;

async function refreshNas() {
  if (!authenticated) return;
  if (nasRefreshPromise) return nasRefreshPromise;
  const reqEpoch = epoch;
  nasRefreshPromise = (async () => {
    try {
      const data = await api('/api/nas');
      if (reqEpoch !== epoch) return;
      nas.connections = Array.isArray(data.connections) ? data.connections.filter((item) => item && item.id) : [];
      nas.protocols = data.protocols && typeof data.protocols === 'object' ? data.protocols : nas.protocols;
      nas.encryption = data.encryption !== false;
      nas.archive = data.archive !== false;
      nas.backupRoots = Array.isArray(data.backup_roots) ? data.backup_roots.filter((item) => typeof item === 'string') : [];
      nas.loaded = true;
      if (nas.activeId && !nasActive()) setFilesMode('ps5');
      scheduleNasWriteRefresh();
    } catch (error) {
      if (reqEpoch !== epoch) return;
      if (error.status === 401) showLogin(error.message);
    } finally {
      nasRefreshPromise = null;
    }
    if (reqEpoch !== epoch) return;
    renderNasRail();
    if (files.mode === 'nas' && nasActive()) {
      renderNasStatus();
      updateNasControls();
    }
    maybeAutoOpenNas();
  })();
  return nasRefreshPromise;
}

function renderNasRail() {
  const box = $('nas-list');
  if (!box) return;
  const fragment = document.createDocumentFragment();
  if (nas.loaded && !nas.connections.length) {
    fragment.append(makeElement('p', 'files-rail-empty', '还没有 NAS。添加后可在 PS5 未连接时管理 NAS 文件，或把文件传到 PS5。'));
  }
  for (const item of nas.connections) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'files-vol nas-vol';
    const active = files.mode === 'nas' && item.id === nas.activeId;
    if (active) button.dataset.active = 'true';
    button.setAttribute('aria-pressed', String(active));
    button.setAttribute('aria-label', `打开 NAS ${item.name}（${NAS_PROTOCOL[item.protocol] || item.protocol} ${item.host}）`);
    const top = makeElement('div', 'files-vol-top');
    top.append(makeIcon('i-nas'), makeElement('span', 'files-vol-name', item.name));
    const sub = makeElement('div', 'files-vol-sub');
    const write = !item.write_checked ? '检测中' : item.writable ? '可写' : '只读';
    sub.append(makeElement('span', 'mono', `${item.host}${item.share ? `/${item.share}` : ''}`),
      makeElement('span', '', `${NAS_PROTOCOL[item.protocol] || item.protocol} · ${write}`));
    if (item.write_checked && !item.writable && item.write_error) button.title = item.write_error;
    button.append(top, sub);
    if (item.credentials_ok === false) button.append(makeElement('p', 'files-vol-foot nas-warn', '账号无法解密，请编辑后重新填写'));
    button.addEventListener('click', () => openNas(item.id));
    fragment.append(button);
  }
  box.replaceChildren(fragment);
}

function openNas(id, targetPath = '') {
  const changed = nas.activeId !== id;
  if (changed) {
    nas.activeId = id;
    nas.selected.clear();
    nas.entries = [];
    $('nas-filter').value = '';
  }
  setFilesMode('nas');
  const path = targetPath || (!changed && nas.path && nas.entries.length ? nas.path : '/');
  loadNasPath(path);
}

// When the PS5 file service cannot be used (never configured or unreachable),
// land on the first NAS connection instead of the console's empty pane.
function maybeAutoOpenNas() {
  if (filesAutoNasChecked || files.mode !== 'ps5' || !files.info || !nas.loaded) return;
  if (!nas.connections.length) return;
  const info = files.info;
  if (info.configured && info.reachable) return;
  filesAutoNasChecked = true;
  openNas(nas.connections[0].id);
}

function openNasInFiles(nasId, path) {
  const target = str(nasId);
  if (!target) {
    toast('未找到对应的 NAS 连接。', 'warning');
    return;
  }
  const reqEpoch = epoch;
  let tries = 0;
  const go = () => {
    if (!authenticated || reqEpoch !== epoch) return;
    if (nas.loaded && nas.connections.some((item) => item.id === target)) {
      openNas(target, path || '/');
      return;
    }
    if ((tries += 1) < 60) setTimeout(go, 200);
    else toast('未找到对应的 NAS 连接，请刷新后再试。', 'warning');
  };
  if (location.hash === '#/files') go();
  else {
    location.hash = '#/files';
    setTimeout(go, 120);
  }
}

async function loadNasPath(path) {
  const item = nasActive();
  if (!item || !authenticated) return;
  const seq = ++nas.seq;
  nas.loading = true;
  nas.error = '';
  nas.path = path;
  nas.selected.clear();
  renderNasPane();
  try {
    const data = await api(`/api/nas/list?id=${encodeURIComponent(item.id)}&path=${encodeURIComponent(path)}`);
    if (seq !== nas.seq) return;
    nas.path = str(data.path) || path;
    playEnter($('nas-body'));
    nas.entries = (Array.isArray(data.entries) ? data.entries : []).filter((entry) => entry && entry.name && !isAppleDouble(str(entry.name))).map((entry) => ({
      name: str(entry.name), path: str(entry.path), dir: entry.dir === true,
      size: Number(entry.size) || 0, mtime: Number(entry.mtime) || null
    }));
  } catch (error) {
    if (seq !== nas.seq) return;
    if (error.status === 401) {
      showLogin(error.message);
      return;
    }
    nas.entries = [];
    nas.error = error.message;
  } finally {
    if (seq === nas.seq) {
      nas.loading = false;
      renderNasPane();
    }
  }
}

function nasVisibleEntries() {
  const query = $('nas-filter').value.trim().toLowerCase();
  if (!query) return nas.entries;
  return nas.entries.filter((entry) => {
    if (entry.name.toLowerCase().includes(query)) return true;
    const titleId = typeof titleIdOf === 'function' ? titleIdOf(entry.name) : '';
    const titleEntry = titleId && typeof titleNames !== 'undefined' ? titleNames.cache.get(titleId) : null;
    if (!titleEntry) return false;
    return [titleEntry.name, titleEntry.zh, titleEntry.en].some((val) => val && String(val).toLowerCase().includes(query));
  });
}

function renderNasRows() {
  const body = $('nas-body');
  if (!body) return;
  const visible = nasVisibleEntries();
  if (nas.loading) body.replaceChildren(tableEmptyRow(4, '正在读取 NAS…'));
  else if (nas.error) body.replaceChildren(tableEmptyRow(4, '读取失败，请检查连接设置后重试。'));
  else if (!nas.entries.length) body.replaceChildren(tableEmptyRow(4, '这个文件夹是空的。'));
  else if (!visible.length) body.replaceChildren(tableEmptyRow(4, '没有匹配的文件。'));
  else body.replaceChildren(...visible.map(nasRow));
  renderNasStatus();
  updateNasControls();
}

function renderNasPane() {
  const item = nasActive();
  if (!item || !$('nas-body')) return;
  const crumbs = document.createDocumentFragment();
  const root = makeElement('button', 'files-crumb', item.name);
  root.type = 'button';
  root.addEventListener('click', () => loadNasPath('/'));
  crumbs.append(root);
  let acc = '';
  const parts = nas.path.split('/').filter(Boolean);
  parts.forEach((part, index) => {
    acc += `/${part}`;
    const target = acc;
    crumbs.append(makeElement('span', 'files-crumb-sep', '/'));
    const crumb = makeElement('button', 'files-crumb', part);
    crumb.type = 'button';
    if (index === parts.length - 1) crumb.setAttribute('aria-current', 'page');
    crumb.addEventListener('click', () => loadNasPath(target));
    crumbs.append(crumb);
  });
  if (!parts.length) root.setAttribute('aria-current', 'page');
  $('nas-crumbs').replaceChildren(crumbs);

  const errorNode = $('nas-error');
  errorNode.textContent = nas.error;
  errorNode.hidden = !nas.error;
  renderNasRows();
}

function renderNasStatus() {
  const plain = nas.entries.filter((entry) => !entry.dir);
  const total = plain.reduce((sum, entry) => sum + entry.size, 0);
  const chosen = nas.entries.filter((entry) => nas.selected.has(entry.path));
  const chosenBytes = chosen.reduce((sum, entry) => sum + (entry.dir ? 0 : entry.size), 0);
  let text = nas.loading ? '' : `${nas.entries.length - plain.length} 个文件夹 · ${plain.length} 个文件 · 合计 ${formatBytes(total)}`;
  if (!nas.loading && chosen.length) {
    text += ` · 已选 ${chosen.length} 项`;
    if (chosenBytes) text += `（文件 ${formatBytes(chosenBytes)}${chosen.some((entry) => entry.dir) ? '，另含文件夹' : ''}）`;
  }
  const item = nasActive();
  if (!nas.loading && item) {
    if (!item.write_checked) text += nas.writeRefreshTries >= 5 ? ' · 写入权限未知' : ' · 正在检测写入权限…';
    else if (!item.writable) text += ` · NAS 只读${item.write_error ? `（${item.write_error}）` : '（无法上传、新建或删除）'}`;
    else text += ' · 可写';
  }
  $('nas-status').textContent = text;
}

function nasInstallSelection() {
  const byPath = new Map(nas.entries.map((entry) => [entry.path, entry]));
  const items = [];
  const packages = [];
  const cheats = [];
  const ignored = [];
  for (const path of nas.selected) {
    const entry = byPath.get(path);
    if (!entry) continue;
    if (isNasPackage(entry)) {
      items.push({ kind: 'package', entry });
      packages.push(entry);
    } else if (isNasCheat(entry)) {
      items.push({ kind: 'cheat', entry });
      cheats.push(entry);
    } else {
      ignored.push(entry);
    }
  }
  return { items, packages, cheats, ignored };
}

function nasArchiveSelection() {
  if (nas.selected.size !== 1) return null;
  const [path] = nas.selected;
  const entry = nas.entries.find((item) => item.path === path);
  // macOS leaves ._name metadata files next to every volume; they are not archives.
  return isNasArchive(entry) ? entry : null;
}

function nasArchiveSelections() {
  if (!nas.selected.size) return [];
  const byPath = new Map(nas.entries.map((entry) => [entry.path, entry]));
  const archives = [];
  const seenGroups = new Set();
  for (const path of nas.selected) {
    const entry = byPath.get(path);
    if (!isNasArchive(entry)) return [];
    const group = nasArchiveGroupKey(entry.name);
    if (seenGroups.has(group)) continue;
    seenGroups.add(group);
    archives.push(entry);
  }
  return archives;
}

function nasSelectionOrderMap() {
  const order = new Map();
  const install = nasInstallSelection();
  if (install.items.length >= 2) {
    install.items.forEach((item, index) => order.set(item.entry.path, index + 1));
    return order;
  }
  const archives = nasArchiveSelections();
  if (archives.length >= 2) {
    const groupIndex = new Map();
    archives.forEach((entry, index) => groupIndex.set(nasArchiveGroupKey(entry.name), index + 1));
    const byPath = new Map(nas.entries.map((entry) => [entry.path, entry]));
    for (const path of nas.selected) {
      const entry = byPath.get(path);
      if (!entry) continue;
      const idx = groupIndex.get(nasArchiveGroupKey(entry.name));
      if (idx) order.set(path, idx);
    }
  }
  return order;
}

function syncNasOrderBadges() {
  const order = nasSelectionOrderMap();
  for (const badge of $$('#nas-body .nas-order-badge')) {
    const idx = order.get(badge.dataset.nasOrder);
    badge.textContent = idx ? String(idx) : '';
    badge.hidden = !idx;
  }
}

function nasRow(entry) {
  const row = document.createElement('tr');
  row.dataset.dir = String(entry.dir);
  // Phones: tapping a file row toggles its checkbox (folders open instead).
  row.addEventListener('click', (event) => {
    if (entry.dir || !isPhone() || event.target.closest('button, input, label')) return;
    box.click();
  });
  const check = makeElement('td', 'check-cell');
  const box = document.createElement('input');
  box.type = 'checkbox';
  box.checked = nas.selected.has(entry.path);
  box.setAttribute('aria-label', `选择 ${entry.name}`);
  box.addEventListener('change', () => {
    if (box.checked) nas.selected.add(entry.path);
    else nas.selected.delete(entry.path);
    renderNasStatus();
    updateNasControls();
  });
  check.append(box);
  const nameCell = document.createElement('td');
  const wrap = makeElement('div', 'files-name');
  const icon = makeIcon(entry.dir ? 'i-folder' : 'i-file');
  if (entry.dir) icon.classList.add('folder');
  wrap.append(icon);
  const badge = makeElement('span', 'nas-order-badge', '');
  badge.dataset.nasOrder = entry.path;
  badge.hidden = true;
  wrap.append(badge);
  if (entry.dir) {
    const open = makeElement('button', 'files-name-button', entry.name);
    open.type = 'button';
    open.setAttribute('aria-label', `打开文件夹 ${entry.name}`);
    open.addEventListener('click', () => loadNasPath(entry.path));
    wrap.append(withTitleLabel(open, entry.name));
  } else {
    wrap.append(withTitleLabel(makeElement('span', 'files-name-text', entry.name), entry.name));
    const action = nasRowAction(entry);
    if (action) wrap.append(action);
  }
  nameCell.append(wrap);
  const actionCell = document.createElement('td');
  actionCell.className = 'files-actions-col';
  const menuButton = document.createElement('button');
  menuButton.type = 'button';
  menuButton.className = 'files-row-menu';
  menuButton.dataset.nasMenuButton = entry.path;
  menuButton.setAttribute('aria-label', `更多操作：${entry.name}`);
  menuButton.setAttribute('aria-haspopup', 'menu');
  menuButton.setAttribute('aria-expanded', 'false');
  menuButton.append(makeIcon('i-menu'));
  actionCell.append(menuButton);
  row.append(check, nameCell,
    makeElement('td', 'num files-size-col', entry.dir ? '—' : formatBytes(entry.size)),
    makeElement('td', 'num files-time-col', formatFileTime(entry.mtime)), actionCell);
  row.addEventListener('dblclick', (event) => {
    if (!event.target.closest('button, input') && entry.dir) loadNasPath(entry.path);
  });
  return row;
}

function updateNasControls() {
  if (!$('nas-send')) return;
  const locked = !authenticated || nas.loading || nas.busy || nas.opBusy || nasInstall.busy || files.busy;
  const reachable = Boolean(files.info && files.info.reachable);
  const item = nasActive();
  const canManage = Boolean(item) && !locked;
  for (const [id, label] of [['nas-upload', '上传文件到当前 NAS 文件夹'], ['nas-mkdir', '在当前 NAS 文件夹新建文件夹']]) {
    const button = $(id);
    if (!button) continue;
    button.disabled = !canManage;
    button.title = !item ? '请先在左侧选择 NAS 连接'
      : item.write_checked && !item.writable ? `NAS 账号为只读${item.write_error ? `：${item.write_error}` : ''}`
        : !item.write_checked ? '正在检测 NAS 写入权限；检测前仍可尝试写入'
        : label;
  }
  $('nas-send').disabled = locked || !nas.selected.size || !reachable;
  $('nas-send').title = reachable ? '' : '需要先连接 PS5 文件服务';
  const install = nasInstallSelection();
  const installBtn = $('nas-install');
  if (installBtn) {
    const count = install.items.length;
    installBtn.disabled = locked || !count || !reachable;
    let label = '安装 PKG';
    if (count > 0) {
      if (install.packages.length && install.cheats.length) label = `顺序安装（${count}）`;
      else if (install.cheats.length) label = count > 1 ? `导入金手指（${count}）` : '导入金手指';
      else label = count > 1 ? `安装 PKG（${count}）` : '安装 PKG';
    }
    if ($('nas-install-label')) $('nas-install-label').textContent = label;
    installBtn.title = !reachable ? '需要先连接 PS5 文件服务'
      : count ? `按勾选顺序串行执行选中的 ${count} 项`
        : '勾选一个或多个 .pkg / .fpkg（或金手指 .zip）后可按顺序安装';
  }
  const archives = nasArchiveSelections();
  $('nas-extract').disabled = locked || !archives.length || !reachable || nas.archive === false;
  if ($('nas-extract-label')) $('nas-extract-label').textContent = archives.length > 1 ? `解压安装（${archives.length}）` : '解压安装';
  $('nas-extract').title = nas.archive === false ? '服务器没有安装解压库（python3-libarchive-c）'
    : !reachable ? '需要先连接 PS5 文件服务'
      : archives.length ? (archives.length > 1 ? `按勾选顺序依次解压安装 ${archives.length} 个压缩包` : '')
        : '勾选一个或多个 .rar / .partNN.rar 分卷后可以解压安装';
  $('nas-refresh').disabled = locked;
  $('nas-edit').disabled = !authenticated || !item;
  $('nas-add').disabled = !authenticated;
  for (const button of $$('#nas-body [data-nas-menu-button]')) button.disabled = !canManage;
  for (const button of $$('#nas-body .nas-row-action')) button.disabled = locked || !reachable;
  for (const button of $$('#nas-menu [data-nas-menu]')) button.disabled = locked || !nas.menuTarget;
  const all = $('nas-select-all');
  const visible = nasVisibleEntries();
  const chosen = visible.filter((entry) => nas.selected.has(entry.path)).length;
  all.disabled = locked || !visible.length;
  all.checked = visible.length > 0 && chosen === visible.length;
  all.indeterminate = chosen > 0 && chosen < visible.length;
  syncNasOrderBadges();
}

/* ── NAS 文件管理（浏览 / 上传 / 下载 / 重命名 / 复制 / 移动 / 删除） ── */

async function runNasOp(action) {
  if (nas.opBusy) return false;
  nas.opBusy = true;
  updateNasControls();
  try {
    await action();
    return true;
  } catch (error) {
    if (error.status === 401) {
      showLogin(error.message);
      return false;
    }
    toast(error.message || 'NAS 操作失败。', 'error');
    return false;
  } finally {
    nas.opBusy = false;
    updateNasControls();
  }
}

function nasDownload(entry) {
  const item = nasActive();
  if (!item || !entry || entry.dir) return;
  const link = document.createElement('a');
  link.href = `/api/nas/download?id=${encodeURIComponent(item.id)}&path=${encodeURIComponent(entry.path)}`;
  link.setAttribute('download', entry.name);
  link.rel = 'noopener';
  document.body.append(link);
  link.click();
  link.remove();
}

function moveNasTo(mode, entry) {
  const item = nasActive();
  if (!item || !entry) return;
  const parent = nasParentPath(entry.path);
  openNasDirPicker({
    nasId: item.id,
    initialPath: parent,
    title: mode === 'copy' ? `复制 ${entry.name} 到…` : `移动 ${entry.name} 到…`,
    subtitle: `选择 NAS「${item.name}」上的目标文件夹。`,
    noteText: '只会显示当前 NAS 连接里的文件夹；同名目标已存在时会拒绝。',
    onPick: (destination) => {
      const target = filesJoin(destination || '/', entry.name);
      if (target === entry.path) return;
      runNasOp(async () => {
        await api(mode === 'copy' ? '/api/nas/copy' : '/api/nas/move',
          { id: item.id, from: entry.path, to: target });
        toast(mode === 'copy' ? `已复制到 ${target}。` : `已移动到 ${target}。`, 'success');
        loadNasPath(nas.path);
      });
    }
  });
}

function openNasMenu(trigger) {
  const path = trigger.dataset.nasMenuButton;
  const entry = nas.entries.find((item) => item.path === path);
  if (!entry) return;
  closeNasMenu({ restoreFocus: false });
  nas.menuTarget = entry;
  nas.menuTrigger = trigger;
  const menu = $('nas-menu');
  const labels = {
    download: entry.dir ? '文件名' : `下载 ${entry.name}`,
    rename: `重命名 ${entry.name}`,
    copy: `复制 ${entry.name} 到…`,
    move: `移动 ${entry.name} 到…`,
    remove: `删除 ${entry.name}`
  };
  for (const item of $$('#nas-menu [data-nas-menu]')) {
    const action = item.dataset.nasMenu;
    item.disabled = !authenticated || nas.opBusy;
    if (action === 'download') item.hidden = entry.dir;
    item.setAttribute('aria-label', labels[action] || action);
  }
  if (isPhone()) {
    const items = $$('#nas-menu [data-nas-menu]').filter((item) => !item.hidden && !item.disabled).map((item) => {
      const use = item.querySelector('use');
      return {
        label: item.textContent.trim(),
        icon: use ? str(use.getAttribute('href')).replace('#', '') : '',
        danger: item.dataset.tone === 'danger',
        onSelect: () => {
          trigger.setAttribute('aria-expanded', 'false');
          onNasMenuAction({ target: item });
          nas.menuTarget = null;
          nas.menuTrigger = null;
        }
      };
    });
    const sub = [entry.dir ? '文件夹' : formatBytes(entry.size), formatFileTime(entry.mtime)].filter(Boolean).join(' · ');
    trigger.setAttribute('aria-expanded', 'true');
    openActionSheet({
      title: entry.name,
      sub,
      items,
      returnFocus: trigger,
      onDismiss: () => {
        trigger.setAttribute('aria-expanded', 'false');
        nas.menuTarget = null;
        nas.menuTrigger = null;
      }
    });
    return;
  }
  menu.hidden = false;
  const rect = trigger.getBoundingClientRect();
  const menuRect = menu.getBoundingClientRect();
  let left = Math.min(rect.right - menuRect.width, window.innerWidth - menuRect.width - 8);
  left = Math.max(8, left);
  let top = rect.bottom + 6;
  if (top + menuRect.height > window.innerHeight - 8) top = Math.max(8, rect.top - menuRect.height - 6);
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
  trigger.setAttribute('aria-expanded', 'true');
  const first = menu.querySelector('button:not(:disabled)');
  if (first) first.focus({ preventScroll: true });
}

function closeNasMenu({ restoreFocus = true } = {}) {
  const menu = $('nas-menu');
  if (!menu || menu.hidden) return;
  const trigger = nas.menuTrigger;
  menu.hidden = true;
  if (trigger) trigger.setAttribute('aria-expanded', 'false');
  nas.menuTarget = null;
  nas.menuTrigger = null;
  if (restoreFocus && trigger && trigger.isConnected) trigger.focus({ preventScroll: true });
}

function onNasMenuAction(event) {
  const item = event.target.closest ? event.target.closest('[data-nas-menu]') : null;
  if (!item) return;
  const action = item.dataset.nasMenu;
  const entry = nas.menuTarget;
  closeNasMenu({ restoreFocus: false });
  if (!entry) return;
  if (action === 'download') nasDownload(entry);
  else if (action === 'rename') openFilesNameDialog('rename', entry, 'nas');
  else if (action === 'copy') moveNasTo('copy', entry);
  else if (action === 'move') moveNasTo('move', entry);
  else if (action === 'remove') openFilesDelete(entry, 'nas');
}

function onNasViewClick(event) {
  const button = event.target.closest ? event.target.closest('[data-nas-menu-button]') : null;
  if (!button) return;
  event.preventDefault();
  openNasMenu(button);
}

function queueNasUpload(list) {
  if (!authenticated) return;
  const item = nasActive();
  if (!item) {
    toast('请先在左侧选择 NAS 连接。', 'error');
    return;
  }
  if (files.uploading) {
    toast('已有上传任务正在进行，请稍后再试。', 'info');
    return;
  }
  const items = Array.from(list || []).filter((file) => file && typeof file.name === 'string' && file.size >= 0);
  if (!items.length) {
    toast('没有可上传的文件。', 'info');
    return;
  }
  const existing = new Set(nas.entries.map((entry) => entry.name));
  const clashes = items.filter((file) => existing.has(file.name));
  const start = (overwrite = new Set(), skip = new Set()) => {
    enqueueFilesUploads(items, { overwrite, skip, nasId: item.id, nasDir: nas.path });
  };
  if (clashes.length) {
    const names = clashes.map((file) => file.name);
    openFilesOverwrite(names, (choice) => {
      if (choice === 'cancel') return;
      start(choice === 'overwrite' ? new Set(names) : new Set(), choice === 'skip' ? new Set(names) : new Set());
    });
    return;
  }
  start();
}

function openNasSendDialog() {
  if (!authenticated || !nas.selected.size || !(files.info && files.info.reachable)) return;
  const paths = [...nas.selected];
  const item = nasActive();
  files.destMode = 'nas';
  const chosen = nas.entries.filter((entry) => nas.selected.has(entry.path));
  files.destTarget = {
    name: paths.length === 1 ? paths[0].split('/').pop() : `${paths.length} 项`, paths, nasId: item.id,
    bytes: chosen.reduce((sum, entry) => sum + (entry.dir ? 0 : entry.size), 0),
    hasFolders: chosen.some((entry) => entry.dir)
  };
  files.destPath = files.path;
  $('files-dest-title').textContent = '传到 PS5…';
  $('files-dest-description').textContent = `把 ${item.name} 上选中的 ${paths.length} 项（文件夹会连同内容）传到所选的 PS5 文件夹。传输由服务器执行，可以关闭页面。`;
  $('files-dest-confirm').querySelector('.button-label').textContent = '开始传输';
  $('files-dest-confirm').setAttribute('aria-label', '开始把 NAS 文件传到所选的 PS5 文件夹');
  $('files-dest-overwrite-row').hidden = false;
  $('files-dest-extract-row').hidden = true;
  $('files-dest-cheats-row').hidden = true;
  if ($('files-dest-queue')) $('files-dest-queue').hidden = true;
  $('files-dest-archive').hidden = true;
  $('files-dest-error').textContent = '';
  $('files-dest-error').hidden = true;
  $('files-dest-cancel').disabled = false;
  $('files-dest-confirm').disabled = false;
  $('files-dest-dialog').showModal();
  $('files-dest-cancel').focus({ preventScroll: true });
  loadFilesDest(files.path);
}

function describeNasExtract() {
  const target = files.destTarget;
  if (files.destMode !== 'extract' || !target) return;
  const merge = $('files-dest-extract-mode').value === 'merge';
  const count = Array.isArray(target.items) ? target.items.length : 1;
  const first = Array.isArray(target.items) && target.items[0] ? target.items[0].info : target.info;
  const game = first && first.title ? first.title : '游戏';
  if (count > 1) {
    $('files-dest-description').textContent = merge
      ? `按以下顺序依次把 ${count} 个压缩包覆盖进所选的游戏文件夹（例如 ${game}），适合按顺序应用补丁或 DLC。每个包校验通过后才会替换。`
      : `按以下顺序依次在所选文件夹（例如 /mnt/ext0/games）下解压安装 ${count} 个压缩包。服务器逐个边读 NAS 边写入 PS5，不占服务器磁盘；可以关闭页面。`;
    return;
  }
  $('files-dest-description').textContent = merge
    ? `把压缩包里的文件覆盖进所选的游戏文件夹（例如 ${game}），用于补丁或 DLC。全部解压并校验通过后才会替换，失败不会改动原游戏。`
    : `在所选文件夹（例如 /mnt/ext0/games）下新建以游戏编号命名的文件夹。服务器边读 NAS 边解压，直接写进 PS5，不占服务器磁盘；可以关闭页面。`;
}

function renderNasExtractQueue() {
  const list = $('files-dest-queue');
  const target = files.destTarget;
  if (!list) return;
  if (files.destMode !== 'extract' || !target || !Array.isArray(target.items) || target.items.length <= 1) {
    list.hidden = true;
    list.replaceChildren();
    return;
  }
  const locked = Boolean(files.busy || target.inspecting);
  const fragment = document.createDocumentFragment();
  target.items.forEach((item, index) => {
    const row = makeElement('li', 'ps5-seq-row');
    row.append(makeElement('span', 'ps5-seq-index', String(index + 1)));
    const main = makeElement('div', 'ps5-seq-main');
    main.append(makeElement('span', 'ps5-seq-name', item.info && item.info.base ? item.info.base : item.name));
    let meta = '等待检查…';
    if (item.error) meta = `检查失败：${item.error}`;
    else if (item.info) {
      const parts = [item.info.parts > 1 ? `${item.info.parts} 个分卷` : '单个压缩包', formatBytes(item.info.bytes)];
      if (item.info.unpacked) parts.push(`解压后 ${formatBytes(item.info.unpacked)}`);
      if (item.info.title) parts.push(item.info.title);
      if (item.cheats && item.cheats.length) parts.push(`含 ${item.cheats.length} 个金手指`);
      meta = parts.join(' · ');
    }
    main.append(makeElement('span', 'ps5-seq-key', meta));
    const tools = makeElement('div', 'ps5-seq-tools');
    const up = makeElement('button', 'button button-secondary button-small', '↑');
    up.type = 'button';
    up.disabled = locked || index === 0;
    up.dataset.destExtractMove = '-1';
    up.dataset.destExtractIndex = String(index);
    up.setAttribute('aria-label', `上移 ${item.name}`);
    const down = makeElement('button', 'button button-secondary button-small', '↓');
    down.type = 'button';
    down.disabled = locked || index === target.items.length - 1;
    down.dataset.destExtractMove = '1';
    down.dataset.destExtractIndex = String(index);
    down.setAttribute('aria-label', `下移 ${item.name}`);
    const remove = makeElement('button', 'button button-secondary button-small', '移除');
    remove.type = 'button';
    remove.disabled = locked;
    remove.dataset.destExtractRemove = '1';
    remove.dataset.destExtractIndex = String(index);
    remove.setAttribute('aria-label', `移除 ${item.name}`);
    tools.append(up, down, remove);
    row.append(main, tools);
    fragment.append(row);
  });
  list.replaceChildren(fragment);
  list.hidden = false;
}

function refreshNasExtractState() {
  const target = files.destTarget;
  if (files.destMode !== 'extract' || !target || !Array.isArray(target.items)) return;
  const count = target.items.length;
  $('files-dest-title').textContent = count > 1 ? `按顺序解压安装 ${count} 个压缩包到 PS5…` : '解压安装到 PS5…';
  target.bytes = target.items.reduce((sum, item) => sum + (Number(item.info && item.info.bytes) || 0), 0);
  target.unpacked = target.items.reduce((sum, item) => sum + (Number(item.info && item.info.unpacked) || 0), 0);
  target.info = target.items[0] ? target.items[0].info : null;
  target.path = target.items[0] ? target.items[0].path : '';
  target.name = count === 1 ? target.items[0].name : `${count} 个压缩包`;
  const allCheats = [...new Set(target.items.flatMap((item) => item.cheats || []))];
  target.cheats = allCheats;
  if (allCheats.length) {
    $('files-dest-cheats-label').textContent = allCheats.length === 1
      ? `同时导入金手指（${allCheats[0].split('/').pop()}）`
      : `同时导入金手指（共 ${allCheats.length} 个 ZIP）`;
    if ($('files-dest-cheats-row').hidden) $('files-dest-cheats').checked = true;
    $('files-dest-cheats-row').hidden = false;
  } else {
    $('files-dest-cheats-row').hidden = true;
  }
  const infoNode = $('files-dest-archive');
  const failed = target.items.find((item) => item.error);
  const ready = count > 0 && !target.inspecting && target.items.every((item) => item.info && !item.error);
  if (target.inspecting) {
    const done = target.items.filter((item) => item.info || item.error).length;
    infoNode.textContent = count > 1 ? `正在检查压缩包（${done} / ${count}）…` : '正在检查压缩包…';
    infoNode.hidden = false;
  } else if (count === 1 && target.items[0].info) {
    const data = target.items[0].info;
    const parts = [`${data.format || 'RAR5'}`, data.parts > 1 ? `${data.parts} 个分卷` : '单个压缩包', `共 ${formatBytes(data.bytes)}`];
    if (data.unpacked) parts.push(`解压后 ${formatBytes(data.unpacked)}`);
    if (data.files) parts.push(`${data.files} 个文件`);
    if (data.title) parts.push(`游戏编号 ${data.title}`);
    if (data.engine === 'unrar') parts.push(`unrar 引擎${data.memory ? `（约需 ${formatBytes(data.memory)} 内存）` : ''}`);
    infoNode.textContent = parts.join(' · ');
    infoNode.hidden = false;
  } else if (count > 1 && ready) {
    const parts = [`共 ${count} 个压缩包`, `压缩包合计 ${formatBytes(target.bytes)}`];
    if (target.unpacked) parts.push(`解压后约 ${formatBytes(target.unpacked)}`);
    infoNode.textContent = parts.join(' · ');
    infoNode.hidden = false;
  } else {
    infoNode.hidden = true;
  }
  let errorMsg = '';
  if (count > NAS_EXTRACT_LIMIT) errorMsg = `一次最多选择 ${NAS_EXTRACT_LIMIT} 个压缩包，请先移除多余项。`;
  else if (failed) errorMsg = `${failed.name}：${failed.error}`;
  else if (!count) errorMsg = '压缩包列表为空，请取消后重新选择。';
  $('files-dest-error').textContent = errorMsg;
  $('files-dest-error').hidden = !errorMsg;
  $('files-dest-confirm').disabled = !ready || Boolean(errorMsg) || files.busy;
  renderNasExtractQueue();
  describeNasExtract();
  renderFilesDestSpace();
}

function moveNasExtractItem(index, delta) {
  const target = files.destTarget;
  if (files.destMode !== 'extract' || !target || !Array.isArray(target.items) || files.busy || target.inspecting) return;
  const next = index + delta;
  if (index < 0 || next < 0 || next >= target.items.length) return;
  const [moved] = target.items.splice(index, 1);
  target.items.splice(next, 0, moved);
  refreshNasExtractState();
}

function removeNasExtractItem(index) {
  const target = files.destTarget;
  if (files.destMode !== 'extract' || !target || !Array.isArray(target.items) || files.busy || target.inspecting) return;
  if (index < 0 || index >= target.items.length) return;
  target.items.splice(index, 1);
  refreshNasExtractState();
}

let nasExtractAbort = null;

async function openNasExtractDialog() {
  const entries = nasArchiveSelections();
  const item = nasActive();
  if (!authenticated || !entries.length || !item || !(files.info && files.info.reachable)) return;
  if (nasExtractAbort) { try { nasExtractAbort.abort(); } catch { /* ignore */ } }
  const controller = new AbortController();
  nasExtractAbort = controller;
  const reqEpoch = epoch;
  files.destMode = 'extract';
  const items = entries.map((entry) => ({ entry, name: entry.name, path: entry.path, info: null, cheats: [], error: '' }));
  const target = {
    name: entries.length === 1 ? entries[0].name : `${entries.length} 个压缩包`,
    path: entries[0].path, nasId: item.id, bytes: null, unpacked: 0, info: null,
    cheats: [], items, inspecting: true
  };
  files.destTarget = target;
  files.destPath = files.path;
  $('files-dest-confirm').querySelector('.button-label').textContent = '开始解压安装';
  $('files-dest-confirm').setAttribute('aria-label', '开始把压缩包按顺序解压安装到所选的 PS5 文件夹');
  $('files-dest-overwrite-row').hidden = true;
  $('files-dest-extract-row').hidden = false;
  $('files-dest-cheats-row').hidden = true;
  $('files-dest-cheats').checked = false;
  $('files-dest-extract-mode').value = 'install';
  $('files-dest-cancel').disabled = false;
  refreshNasExtractState();
  $('files-dest-dialog').showModal();
  $('files-dest-cancel').focus({ preventScroll: true });
  loadFilesDest(files.path);
  let nextIdx = 0;
  let abortedAuth = false;
  const worker = async () => {
    while (nextIdx < target.items.length) {
      if (files.destTarget !== target || reqEpoch !== epoch || abortedAuth || controller.signal.aborted) return;
      const entry = target.items[nextIdx++];
      try {
        entry.info = await api(`/api/nas/archive?id=${encodeURIComponent(item.id)}&path=${encodeURIComponent(entry.path)}`, undefined, 15000, { signal: controller.signal });
        if (files.destTarget !== target || reqEpoch !== epoch) return;
        try {
          const plan = await api(`/api/nas/plan?id=${encodeURIComponent(item.id)}&paths=${encodeURIComponent(entry.path)}`, undefined, 15000, { signal: controller.signal });
          if (files.destTarget === target && Array.isArray(plan.cheats)) {
            entry.cheats = plan.cheats.filter((cheat) => typeof cheat === 'string');
          }
        } catch {
          // Optional: extraction works without cheats.
        }
      } catch (error) {
        if (error && error.aborted) return;
        if (files.destTarget !== target || reqEpoch !== epoch) return;
        if (error.status === 401) {
          abortedAuth = true;
          controller.abort();
          $('files-dest-dialog').close();
          showLogin(error.message);
          return;
        }
        entry.error = error.message;
      }
      if (files.destTarget === target) refreshNasExtractState();
    }
  };
  const workers = Array.from({ length: Math.min(3, target.items.length) }, () => worker());
  await Promise.all(workers);
  if (nasExtractAbort === controller) nasExtractAbort = null;
  if (files.destTarget !== target || abortedAuth) return;
  target.inspecting = false;
  refreshNasExtractState();
}

async function startNasExtract() {
  const target = files.destTarget;
  const items = target && Array.isArray(target.items) ? target.items : [];
  if (!target || !items.length || target.inspecting || !items.every((item) => item.info && !item.error) || !authenticated || files.busy) return;
  if (!files.destPath) {
    $('files-dest-error').textContent = '请选择 PS5 上的目标文件夹。';
    $('files-dest-error').hidden = false;
    return;
  }
  files.busy = true;
  buttonBusy('files-dest-confirm', true, '提交中…');
  renderNasExtractQueue();
  const mode = $('files-dest-extract-mode').value === 'merge' ? 'merge' : 'install';
  const withCheats = !$('files-dest-cheats-row').hidden && $('files-dest-cheats').checked;
  const payload = items.length === 1
    ? { id: target.nasId, path: items[0].path, dest: files.destPath, mode, cheats: withCheats ? items[0].cheats || [] : [] }
    : {
      id: target.nasId, dest: files.destPath, mode,
      items: items.map((item) => ({ path: item.path, title: (item.info && item.info.title) || '', cheats: withCheats ? item.cheats || [] : [] }))
    };
  try {
    const result = await api('/api/nas/extract', payload);
    mergeNasJobs(Array.isArray(result.jobs) && result.jobs.length ? result.jobs : result.job);
    $('files-dest-dialog').close();
    nas.selected.clear();
    renderNasPane();
    toast(items.length > 1
      ? `已按顺序加入 ${items.length} 个解压安装任务 → ${files.destPath}。`
      : `已开始解压安装 ${(items[0].info && items[0].info.base) || items[0].name} → ${files.destPath}。`, 'success');
    files.drawer = true;
    renderFilesTransfers();
    ensureFilesPolling();
    revealFilesTransfers();
  } catch (error) {
    if (error.status === 401) {
      $('files-dest-dialog').close();
      showLogin(error.message);
      return;
    }
    $('files-dest-error').textContent = error.message;
    $('files-dest-error').hidden = false;
  } finally {
    files.busy = false;
    buttonBusy('files-dest-confirm', false, '开始解压安装');
    renderNasExtractQueue();
  }
}

function extractTask(job) {
  const done = job.state === 'done' || job.state === 'done_with_warnings';
  let line = '';
  if (job.files_done) line = job.files_total > job.files_done ? `已解出 ${job.files_done} / ${job.files_total} 个文件` : `已解出 ${job.files_done} 个文件`;
  if (job.state === 'running' && job.current) line += `${line ? ' · ' : ''}当前 ${job.current}`;
  if (done && job.note) line += `${line ? ' · ' : ''}${job.note}`;
  if (done && job.cheat_result && Array.isArray(job.cheat_result.written) && job.cheat_result.written.length) {
    line += `${line ? ' · ' : ''}已导入 ${job.cheat_result.written.length} 个金手指文件，需要在 etaHEN 里重新加载金手指`;
  }
  if (job.cheat_error) line += `${line ? ' · ' : ''}${job.cheat_error}`;
  if (job.state === 'queued' && !line) line = '排队中，等待前一个任务完成后自动解压安装';
  // The hidden staging folder stays behind when the service restarted mid-way.
  if (job.interrupted && job.staging) line += `${line ? ' · ' : ''}可在文件管理页手动删除临时文件夹 ${job.staging}`;
  return {
    key: `nas:${job.id}`, kind: 'extract', name: job.name, state: job.state,
    sub: done && job.result_path ? `已安装到 ${job.result_path}` : `${job.source} → ${job.dest}${job.mode === 'merge' ? '（合并）' : ''}`,
    done: job.bytes_done, total: job.bytes_total, speed: job.speed, elapsed: job.elapsed, eta: job.eta,
    line, error: job.error, errors: job.errors || [],
    interrupted: job.interrupted === true,
    cancel: XFER_ACTIVE.has(job.state) ? () => cancelNasJob(job.id) : null
  };
}

const PACKAGE_STEPS = [['prepare', '准备'], ['transfer', '传输'], ['install', '安装'], ['verify', '确认']];

function packageTask(job) {
  const done = job.state === 'done' || job.state === 'done_with_warnings';
  const index = PACKAGE_STEPS.findIndex(([key]) => key === job.phase);
  const finishing = ['install', 'verify'].includes(job.phase);
  let line = '';
  if (XFER_ACTIVE.has(job.state)) {
    line = job.state === 'queued'
      ? '排队中，等待前一个任务完成后自动安装'
      : PACKAGE_STEPS.map(([key, label], at) => (at === index ? `【${label}】` : label)).join(' → ');
  }
  if (done) line = job.warning || `已安装到 PS5 ${job.host || ''}`.trim();
  if (job.state === 'failed' && ['busy', 'job_running'].includes(job.error_code)) line = 'PS5 上的 tom-ps5-usbnet 正忙，等另一个任务结束后点「重试」';
  return {
    key: `nas:${job.id}`, kind: 'package', name: job.name, state: job.state,
    sub: `${job.source} → PS5 ${job.host || ''}`.trim(),
    done: job.bytes_done, total: job.bytes_total,
    speed: finishing || job.state === 'queued' ? 0 : job.speed,
    elapsed: job.elapsed,
    eta: finishing || job.state === 'queued' ? null : job.eta,
    line, error: job.error, errors: job.errors || [],
    interrupted: job.interrupted === true,
    cancel: XFER_ACTIVE.has(job.state) ? () => cancelNasJob(job.id) : null,
    retry: ['failed', 'canceled'].includes(job.state) ? () => retryNasJob(job.id) : null
  };
}

function nasRowAction(entry) {
  if (entry.dir || isAppleDouble(entry.name)) return null;
  let label = '';
  let handler = null;
  if (isNasPackage(entry)) {
    label = '安装 PKG';
    handler = () => installNasPackage(entry);
  } else if (isNasCheat(entry)) {
    label = '导入金手指';
    handler = () => importNasCheats(entry);
  } else {
    return null;
  }
  const button = makeElement('button', 'button button-secondary button-small nas-row-action', label);
  button.type = 'button';
  button.setAttribute('aria-label', `${label}：${entry.name}`);
  button.disabled = !authenticated || nas.busy || nasInstall.busy || !(files.info && files.info.reachable);
  button.addEventListener('click', handler);
  return button;
}

function openNasInstallDialog(items, { ignored = 0, clearSelection = false } = {}) {
  const active = nasActive();
  const host = files.info && files.info.host;
  if (!authenticated || !active || !(files.info && files.info.reachable) || !Array.isArray(items) || !items.length) return;
  nasInstall.busy = false;
  nasInstall.nasId = active.id;
  nasInstall.nasName = active.name;
  nasInstall.host = host || '';
  nasInstall.items = items.map((item) => ({ kind: item.kind, entry: item.entry }));
  nasInstall.ignored = ignored;
  nasInstall.clearSelection = Boolean(clearSelection);
  $('nas-install-error').textContent = '';
  $('nas-install-error').hidden = true;
  renderNasInstallDialog();
  $('nas-install-dialog').showModal();
  $('nas-install-cancel').focus({ preventScroll: true });
}

function openNasSelectedInstall() {
  const sel = nasInstallSelection();
  if (!sel.items.length) return;
  openNasInstallDialog(sel.items, { ignored: sel.ignored.length, clearSelection: true });
}

function renderNasInstallDialog() {
  const items = nasInstall.items;
  const packages = items.filter((item) => item.kind === 'package');
  const cheats = items.filter((item) => item.kind === 'cheat');
  const host = nasInstall.host || (files.info && files.info.host) || '';
  const multi = items.length > 1;

  if (packages.length && cheats.length) {
    $('nas-install-title').textContent = `按顺序安装选中项目（${items.length} 项）`;
    $('nas-install-description').textContent = `将先按顺序把金手指写入 PS5 /data/etaHEN/cheats，再按列表顺序串行安装 ${packages.length} 个 PKG 到 PS5 ${host}（例如本体 → 升级补丁 → DLC）。需要运行 tom-ps5-usbnet 0.4.0+，安装期间请保持 PS5 开机。`;
  } else if (packages.length) {
    $('nas-install-title').textContent = packages.length > 1 ? `按顺序安装 ${packages.length} 个 PKG` : '安装 PKG';
    $('nas-install-description').textContent = packages.length > 1
      ? `将按以下顺序串行安装到 PS5 ${host}（先安装排在前面的文件，例如本体 → 升级补丁 → DLC）。由主机的 tom-ps5-usbnet 逐个从本服务读取 NAS 上的 PKG，不占服务器磁盘；需要运行 tom-ps5-usbnet 0.4.0+，安装期间请保持 PS5 开机。`
      : `将安装到 PS5 ${host}。由主机的 tom-ps5-usbnet 经本服务直接读取 NAS 上的 PKG，不在服务器磁盘落盘；需要运行 tom-ps5-usbnet 0.4.0+，安装期间请保持 PS5 开机。`;
  } else if (cheats.length) {
    $('nas-install-title').textContent = cheats.length > 1 ? `按顺序导入 ${cheats.length} 个金手指` : '导入金手指';
    $('nas-install-description').textContent = cheats.length > 1
      ? '将按以下顺序把金手指写入 PS5 的 /data/etaHEN/cheats，后导入的同名文件会覆盖前面的。导入后需要在 etaHEN 里重新加载金手指。'
      : '将把金手指写入 PS5 的 /data/etaHEN/cheats，同名文件会被覆盖。导入后需要在 etaHEN 里重新加载金手指。';
  } else {
    $('nas-install-title').textContent = '按顺序安装';
    $('nas-install-description').textContent = '列表为空，请取消后重新勾选要安装的文件。';
  }

  const list = $('nas-install-items');
  const fragment = document.createDocumentFragment();
  items.forEach((item, index) => {
    const row = makeElement('li', 'ps5-seq-row');
    row.append(makeElement('span', 'ps5-seq-index', String(index + 1)));
    const main = makeElement('div', 'ps5-seq-main');
    main.append(makeElement('span', 'ps5-seq-name', item.entry.name));
    const kindText = item.kind === 'cheat' ? '金手指' : 'PKG';
    const meta = [kindText, formatBytes(item.entry.size)];
    const tid = titleIdOf(item.entry.name);
    if (tid) meta.push(tid);
    main.append(makeElement('span', 'ps5-seq-key', meta.join(' · ')));
    const tools = makeElement('div', 'ps5-seq-tools');
    if (multi) {
      const up = makeElement('button', 'button button-secondary button-small', '↑');
      up.type = 'button';
      up.disabled = nasInstall.busy || index === 0;
      up.dataset.nasInstallMove = '-1';
      up.dataset.nasInstallIndex = String(index);
      up.setAttribute('aria-label', `上移 ${item.entry.name}`);
      const down = makeElement('button', 'button button-secondary button-small', '↓');
      down.type = 'button';
      down.disabled = nasInstall.busy || index === items.length - 1;
      down.dataset.nasInstallMove = '1';
      down.dataset.nasInstallIndex = String(index);
      down.setAttribute('aria-label', `下移 ${item.entry.name}`);
      const remove = makeElement('button', 'button button-secondary button-small', '移除');
      remove.type = 'button';
      remove.disabled = nasInstall.busy;
      remove.dataset.nasInstallRemove = '1';
      remove.dataset.nasInstallIndex = String(index);
      remove.setAttribute('aria-label', `移除 ${item.entry.name}`);
      tools.append(up, down, remove);
    }
    row.append(main, tools);
    fragment.append(row);
  });
  list.replaceChildren(fragment);

  const summary = $('nas-install-summary');
  const parts = [];
  if (packages.length) {
    const pkgBytes = packages.reduce((sum, item) => sum + (Number(item.entry.size) || 0), 0);
    parts.push(`${packages.length} 个 PKG（共 ${formatBytes(pkgBytes)}）`);
  }
  if (cheats.length) {
    const cheatBytes = cheats.reduce((sum, item) => sum + (Number(item.entry.size) || 0), 0);
    parts.push(`${cheats.length} 个金手指（共 ${formatBytes(cheatBytes)}）`);
  }
  summary.textContent = parts.length ? `合计：${parts.join(' + ')}` : '';
  summary.hidden = !parts.length;

  const note = $('nas-install-note');
  if (nasInstall.ignored > 0) {
    note.textContent = `已自动忽略 ${nasInstall.ignored} 个非 PKG / 金手指项（文件夹或其它文件请使用「传到 PS5」或「解压安装」）。`;
    note.hidden = false;
  } else {
    note.textContent = '';
    note.hidden = true;
  }

  let limitError = '';
  if (packages.length > NAS_INSTALL_LIMIT) limitError = `一次最多选择 ${NAS_INSTALL_LIMIT} 个 PKG 文件，请先移除多余项。`;
  else if (cheats.length > NAS_INSTALL_LIMIT) limitError = `一次最多选择 ${NAS_INSTALL_LIMIT} 个金手指 ZIP 文件，请先移除多余项。`;
  if (limitError) {
    $('nas-install-error').textContent = limitError;
    $('nas-install-error').hidden = false;
  }
  const actionLabel = packages.length ? '开始安装' : '开始导入';
  const confirmBtn = $('nas-install-confirm');
  const btnLabel = confirmBtn.querySelector('.button-label');
  if (btnLabel && !nasInstall.busy) btnLabel.textContent = actionLabel;
  confirmBtn.disabled = nasInstall.busy || !items.length || Boolean(limitError) || (packages.length > 0 && !host);
  $('nas-install-cancel').disabled = nasInstall.busy;
}

function moveNasInstallItem(index, delta) {
  if (nasInstall.busy) return;
  const next = index + delta;
  if (index < 0 || next < 0 || next >= nasInstall.items.length) return;
  const [moved] = nasInstall.items.splice(index, 1);
  nasInstall.items.splice(next, 0, moved);
  $('nas-install-error').textContent = '';
  $('nas-install-error').hidden = true;
  renderNasInstallDialog();
}

function removeNasInstallItem(index) {
  if (nasInstall.busy || index < 0 || index >= nasInstall.items.length) return;
  nasInstall.items.splice(index, 1);
  $('nas-install-error').textContent = '';
  $('nas-install-error').hidden = true;
  renderNasInstallDialog();
}

async function submitNasInstall() {
  if (nasInstall.busy || !authenticated || !nasInstall.items.length) return;
  const packages = nasInstall.items.filter((item) => item.kind === 'package');
  const cheats = nasInstall.items.filter((item) => item.kind === 'cheat');
  const host = nasInstall.host || (files.info && files.info.host) || '';
  if (packages.length > NAS_INSTALL_LIMIT || cheats.length > NAS_INSTALL_LIMIT) return;
  if (packages.length && !host) {
    $('nas-install-error').textContent = '请先连接 PS5 主机。';
    $('nas-install-error').hidden = false;
    return;
  }
  const idleLabel = packages.length ? '开始安装' : '开始导入';
  nasInstall.busy = true;
  $('nas-install-error').textContent = '';
  $('nas-install-error').hidden = true;
  buttonBusy('nas-install-confirm', true, '提交中…');
  renderNasInstallDialog();
  updateNasControls();
  let cheatSummary = null;
  try {
    if (cheats.length) {
      const payload = cheats.length === 1
        ? { id: nasInstall.nasId, path: cheats[0].entry.path, title: titleIdOf(cheats[0].entry.name) || '' }
        : { id: nasInstall.nasId, paths: cheats.map((item) => item.entry.path) };
      const result = await api('/api/nas/cheats', payload, 60000);
      cheatSummary = {
        written: Array.isArray(result.written) ? result.written.length : 0,
        warnings: Array.isArray(result.warnings) ? result.warnings : [],
        note: str(result.note)
      };
      if (packages.length) {
        // Keep only remaining PKG items in case the subsequent PKG request fails.
        nasInstall.items = packages;
      }
    }
    let queuedCount = 0;
    if (packages.length) {
      const result = await api('/api/nas/install', {
        id: nasInstall.nasId,
        paths: packages.map((item) => item.entry.path),
        host
      }, 90000);
      const added = Array.isArray(result.jobs) && result.jobs.length ? result.jobs : result.job ? [result.job] : [];
      mergeNasJobs(added);
      queuedCount = added.length || packages.length;
    }
    $('nas-install-dialog').close();
    if (nasInstall.clearSelection) nas.selected.clear();
    renderNasPane();
    if (queuedCount && cheatSummary) {
      toast(`已导入 ${cheatSummary.written} 个金手指文件，并按顺序加入 ${queuedCount} 个 PKG 安装任务。`, 'success');
    } else if (queuedCount) {
      toast(queuedCount > 1
        ? `已按顺序加入 ${queuedCount} 个 PKG 安装任务，进度见传输任务。`
        : `已开始安装 ${packages[0].entry.name}，进度见传输任务。`, 'success');
    } else if (cheatSummary) {
      if (cheatSummary.written) {
        toast(`已导入 ${cheatSummary.written} 个金手指文件。${cheatSummary.note}${cheatSummary.warnings.length ? `（${cheatSummary.warnings.length} 条提醒：${str(cheatSummary.warnings[0])}）` : ''}`, cheatSummary.warnings.length ? 'info' : 'success');
      } else {
        toast(`没有导入任何金手指：${str(cheatSummary.warnings[0]) || 'ZIP 里没有 etaHEN 金手指文件'}`, 'error');
      }
    }
    if (queuedCount) {
      files.drawer = true;
      renderFilesTransfers();
      ensureFilesPolling();
      revealFilesTransfers();
    }
  } catch (error) {
    if (error.status === 401) {
      $('nas-install-dialog').close();
      showLogin(error.message);
      return;
    }
    if (cheatSummary && cheatSummary.written) {
      toast(`已先导入 ${cheatSummary.written} 个金手指文件。`, 'info');
    }
    $('nas-install-error').textContent = error.message;
    $('nas-install-error').hidden = false;
  } finally {
    nasInstall.busy = false;
    buttonBusy('nas-install-confirm', false, idleLabel);
    if ($('nas-install-dialog').open) renderNasInstallDialog();
    updateNasControls();
  }
}

function installNasPackage(entry) {
  openNasInstallDialog([{ kind: 'package', entry }], { ignored: 0, clearSelection: false });
}

function importNasCheats(entry) {
  openNasInstallDialog([{ kind: 'cheat', entry }], { ignored: 0, clearSelection: false });
}

async function startNasTransfer() {
  const target = files.destTarget;
  if (!target || !target.paths || !authenticated || files.busy) return;
  if (!files.destPath) {
    $('files-dest-error').textContent = '请选择 PS5 上的目标文件夹。';
    $('files-dest-error').hidden = false;
    return;
  }
  files.busy = true;
  buttonBusy('files-dest-confirm', true, '提交中…');
  try {
    const result = await api('/api/nas/transfer', {
      id: target.nasId, paths: target.paths, dest: files.destPath,
      overwrite: $('files-dest-overwrite').value === 'overwrite' ? 'overwrite' : 'skip',
      auto_register: Boolean(target.hasFolders && titleIdOf(target.name || '')), title: titleIdOf(target.name || '') || ''
    });
    mergeNasJobs(result.job);
    $('files-dest-dialog').close();
    nas.selected.clear();
    renderNasPane();
    toast(`已开始传输 ${target.name} → ${files.destPath}。`, 'success');
    files.drawer = true;
    renderFilesTransfers();
    ensureFilesPolling();
    revealFilesTransfers();
  } catch (error) {
    if (error.status === 401) {
      $('files-dest-dialog').close();
      showLogin(error.message);
      return;
    }
    $('files-dest-error').textContent = error.message;
    $('files-dest-error').hidden = false;
  } finally {
    files.busy = false;
    buttonBusy('files-dest-confirm', false, '开始传输');
  }
}

async function refreshNasJobs() {
  // Jobs run on the server: pick up ones started before this page loaded.
  if (!authenticated) return;
  try {
    const data = await api('/api/transfers');
    nasJobs = Array.isArray(data.jobs) ? data.jobs.filter((job) => job && typeof job === 'object' && job.id) : [];
    renderFilesTransfers();
    ensureFilesPolling();
  } catch (error) {
    if (error.status === 401) showLogin(error.message);
  }
}

const nasJobActions = new Set();

async function retryNasJob(id) {
  if (!authenticated || !id || nasJobActions.has(id)) return;
  nasJobActions.add(id);
  try {
    const result = await api('/api/transfers/retry', { id });
    mergeNasJobs(result.job);
    const kind = result.job && result.job.kind;
    toast(kind === 'package' ? '已重新排队安装。' : kind === 'migrate' ? '已重新排队迁移。' : '已重新排队，PS5 上已有的同名文件会跳过。', 'success');
    renderFilesTransfers();
    ensureFilesPolling();
  } catch (error) {
    if (error.status === 401) {
      showLogin(error.message);
      return;
    }
    toast(error.message, 'error');
  } finally {
    nasJobActions.delete(id);
  }
}

async function cancelNasJob(id) {
  if (!authenticated || !id || nasJobActions.has(id)) return;
  nasJobActions.add(id);
  try {
    await api('/api/transfers/cancel', { id });
    toast('已请求取消传输。', 'info');
  } catch (error) {
    if (error.status === 401) {
      showLogin(error.message);
      return;
    }
    toast(error.message, 'error');
  } finally {
    nasJobActions.delete(id);
  }
  filesTransfersTick();
}

function syncNasDialogProtocol() {
  const protocol = $('nas-protocol').value;
  $('nas-share-group').hidden = protocol !== 'smb';
  $('nas-workgroup-group').hidden = protocol !== 'smb';
  $('nas-tls-group').hidden = protocol === 'smb';
  $('nas-tls-label').textContent = protocol === 'ftp' ? '使用 FTPS（显式 TLS）' : '使用 HTTPS';
  $('nas-port').placeholder = String(NAS_DEFAULT_PORT[protocol] || '');
  const hints = {
    smb: '群晖/威联通/Windows 共享常用 445 端口；共享名留空会先列出所有共享。',
    webdav: '群晖 WebDAV 默认 HTTP 5005 / HTTPS 5006；起始路径可填 /video 等子目录。',
    ftp: '如果 NAS 只开放 FTP，可用此方式；匿名访问时用户名和密码留空。'
  };
  let hint = hints[protocol] || '';
  if (protocol === 'smb' && nas.protocols.smb === false) hint = '服务器缺少 SMB 支持：请在本服务主机执行 apt install python3-smbc 后重启服务。';
  if (nas.encryption === false) hint = '服务器缺少加密组件（python3-cryptography），为保证账号加密保存，暂时无法保存带账号的连接。';
  $('nas-hint').textContent = hint;
}

function nasDialogValues() {
  const port = $('nas-port').value.trim();
  return {
    id: nas.editing ? nas.editing.id : undefined,
    name: $('nas-name').value.trim(),
    protocol: $('nas-protocol').value,
    host: $('nas-host').value.trim(),
    port: port ? Number(port) : null,
    share: $('nas-share').value.trim(),
    path: $('nas-path').value.trim() || '/',
    username: $('nas-username').value,
    password: $('nas-password').value,
    keep_password: true,
    workgroup: $('nas-workgroup').value.trim(),
    tls: $('nas-tls').checked,
    verify_tls: $('nas-verify').checked
  };
}

function openNasDialog(item) {
  if (!authenticated) return;
  nas.editing = item || null;
  $('nas-form').reset();
  $('nas-dialog-title').textContent = item ? `编辑 ${item.name}` : '添加 NAS 存储';
  $('nas-name').value = item ? item.name : '';
  $('nas-protocol').value = item ? item.protocol : 'smb';
  $('nas-host').value = item ? item.host : '';
  $('nas-port').value = item ? String(item.port || '') : '';
  $('nas-share').value = item ? item.share || '' : '';
  $('nas-path').value = item ? item.path || '/' : '/';
  $('nas-username').value = item ? item.username || '' : '';
  $('nas-password').placeholder = item && item.has_password ? '已加密保存，留空则保持不变' : '';
  $('nas-workgroup').value = item ? item.workgroup || '' : '';
  $('nas-tls').checked = Boolean(item && item.tls);
  $('nas-verify').checked = Boolean(item && item.verify_tls);
  $('nas-delete').hidden = !item;
  $('nas-dialog-status').textContent = '';
  $('nas-dialog-error').hidden = true;
  syncNasDialogProtocol();
  $('nas-dialog').showModal();
  $('nas-name').focus({ preventScroll: true });
}

function nasDialogError(message) {
  $('nas-dialog-error').textContent = message || '';
  $('nas-dialog-error').hidden = !message;
}

async function testNasDialog() {
  if (nas.busy) return;
  nas.busy = true;
  nasDialogError('');
  $('nas-dialog-status').textContent = '正在连接 NAS…';
  buttonBusy('nas-test', true, '测试中…');
  try {
    const result = await api('/api/nas/test', nasDialogValues());
    $('nas-dialog-status').textContent = result.write === 'ok'
      ? `连接成功，起始路径下有 ${result.entries} 项，写入测试通过（可写）。`
      : `连接成功，起始路径下有 ${result.entries} 项，但 NAS 拒绝写入：${result.write_error || '未知原因'}。连接只能浏览和作为来源。`;
    if (nas.editing && nas.editing.id) refreshNas();
  } catch (error) {
    if (error.status === 401) {
      $('nas-dialog').close();
      showLogin(error.message);
      return;
    }
    $('nas-dialog-status').textContent = '';
    nasDialogError(error.message);
  } finally {
    nas.busy = false;
    buttonBusy('nas-test', false, '测试连接');
  }
}

async function submitNasDialog(event) {
  event.preventDefault();
  if (nas.busy) return;
  const values = nasDialogValues();
  if (!values.host) {
    nasDialogError('请填写 NAS 地址。');
    $('nas-host').focus();
    return;
  }
  nas.busy = true;
  nasDialogError('');
  buttonBusy('nas-save', true, '保存中…');
  try {
    const result = await api('/api/nas/save', values);
    $('nas-dialog').close();
    toast(`已保存 ${result.connection.name}，正在检测写入权限。`, 'success');
    await refreshNas();
    openNas(result.connection.id);
  } catch (error) {
    if (error.status === 401) {
      $('nas-dialog').close();
      showLogin(error.message);
      return;
    }
    nasDialogError(error.message);
  } finally {
    nas.busy = false;
    buttonBusy('nas-save', false, '保存');
  }
}

async function deleteNasDialog() {
  const item = nas.editing;
  if (!item || nas.busy) return;
  if (!window.confirm(`删除 NAS 连接「${item.name}」？NAS 上的文件不受影响。`)) return;
  nas.busy = true;
  try {
    await api('/api/nas/delete', { id: item.id });
    $('nas-dialog').close();
    toast(`已删除 ${item.name}。`, 'success');
    if (nas.activeId === item.id) {
      nas.activeId = '';
      setFilesMode('ps5');
    }
    await refreshNas();
  } catch (error) {
    nasDialogError(error.message);
  } finally {
    nas.busy = false;
  }
}

function bindNasEvents() {
  $('nas-add').addEventListener('click', () => openNasDialog(null));
  $('nas-edit').addEventListener('click', () => openNasDialog(nasActive()));
  $('nas-refresh').addEventListener('click', () => loadNasPath(nas.path));
  $('nas-upload').addEventListener('click', () => $('nas-upload-input').click());
  $('nas-upload-input').addEventListener('change', (event) => {
    const list = event.target.files ? Array.from(event.target.files) : [];
    event.target.value = '';
    if (list.length) queueNasUpload(list);
  });
  $('nas-mkdir').addEventListener('click', () => openFilesNameDialog('mkdir', null, 'nas'));
  if ($('nas-menu')) $('nas-menu').addEventListener('click', onNasMenuAction);
  const view = $('view-files');
  if (view) view.addEventListener('click', onNasViewClick);
  $('nas-send').addEventListener('click', openNasSendDialog);
  if ($('nas-install')) $('nas-install').addEventListener('click', openNasSelectedInstall);
  $('nas-extract').addEventListener('click', openNasExtractDialog);
  $('files-dest-extract-mode').addEventListener('change', describeNasExtract);
  if ($('files-dest-queue')) {
    $('files-dest-queue').addEventListener('click', (event) => {
      const btn = event.target.closest ? event.target.closest('button') : null;
      if (!btn) return;
      const index = Number(btn.dataset.destExtractIndex);
      if (!Number.isInteger(index)) return;
      if (btn.dataset.destExtractMove) moveNasExtractItem(index, Number(btn.dataset.destExtractMove));
      else if (btn.dataset.destExtractRemove) removeNasExtractItem(index);
    });
  }
  if ($('nas-install-cancel')) $('nas-install-cancel').addEventListener('click', () => $('nas-install-dialog').close());
  if ($('nas-install-confirm')) $('nas-install-confirm').addEventListener('click', submitNasInstall);
  if ($('nas-install-items')) {
    $('nas-install-items').addEventListener('click', (event) => {
      const btn = event.target.closest ? event.target.closest('button') : null;
      if (!btn) return;
      const index = Number(btn.dataset.nasInstallIndex);
      if (!Number.isInteger(index)) return;
      if (btn.dataset.nasInstallMove) moveNasInstallItem(index, Number(btn.dataset.nasInstallMove));
      else if (btn.dataset.nasInstallRemove) removeNasInstallItem(index);
    });
  }
  $('nas-filter').addEventListener('input', renderNasRows);
  $('nas-select-all').addEventListener('change', () => {
    const visible = nasVisibleEntries();
    if ($('nas-select-all').checked) for (const entry of visible) nas.selected.add(entry.path);
    else for (const entry of visible) nas.selected.delete(entry.path);
    for (const box of $$('#nas-body input[type="checkbox"]')) box.checked = $('nas-select-all').checked;
    renderNasStatus();
    updateNasControls();
  });
  $('nas-protocol').addEventListener('change', syncNasDialogProtocol);
  $('nas-form').addEventListener('submit', submitNasDialog);
  $('nas-test').addEventListener('click', testNasDialog);
  $('nas-cancel').addEventListener('click', () => $('nas-dialog').close());
  $('nas-delete').addEventListener('click', deleteNasDialog);
  document.addEventListener('click', (event) => {
    if (event.target.closest && (event.target.closest('#nas-menu') || event.target.closest('[data-nas-menu-button]'))) return;
    closeNasMenu();
  });
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    if ($('nas-menu') && !$('nas-menu').hidden) {
      event.preventDefault();
      closeNasMenu();
    }
  });
}

/* ── PS5 → NAS 备份 ─────────────────────────────────────────────────── */

const nasBackup = { busy: false, entry: null };

function backupSources(entry) {
  const list = [];
  if (entry && entry.path) list.push({ path: entry.path, label: entry.path, checked: true });
  for (const root of nas.backupRoots || []) {
    if (!list.some((item) => item.path === root)) list.push({ path: root, label: `${root}（预设，只读）`, checked: false });
  }
  return list;
}

async function openBackupDialog(entry) {
  if (!authenticated) return;
  if (!nas.loaded) await refreshNas();
  const connections = Array.isArray(nas.connections) ? nas.connections : [];
  if (!connections.length) {
    toast('还没有 NAS 连接：先在文件管理 → NAS 存储里添加并检测写入权限。', 'error');
    return;
  }
  const preferred = connections.find((item) => item.writable)
    || connections.find((item) => !item.write_checked) || connections[0];
  nasBackup.entry = entry;
  $('backup-nas-sources').replaceChildren(...backupSources(entry).map((source) => {
    const wrapper = makeElement('label', 'nas-check');
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.value = source.path;
    input.checked = source.checked;
    wrapper.append(input, makeElement('span', '', source.label));
    return wrapper;
  }));
  const select = $('backup-nas-target');
  select.replaceChildren(...connections.map((item) => {
    const tag = !item.write_checked ? '（检测中）' : item.writable ? '' : '（只读）';
    const option = makeElement('option', '', `${str(item.name) || str(item.host)}${tag}`);
    option.value = item.id;
    return option;
  }));
  select.value = preferred.id;
  showFieldMessage('backup-nas-error', '');
  $('backup-nas-dialog').showModal();
  $('backup-nas-target').focus({ preventScroll: true });
}

function backupPayload() {
  return {
    id: $('backup-nas-target').value,
    paths: $$('#backup-nas-sources input').filter((input) => input.checked).map((input) => input.value),
    dest: $('backup-nas-dest').value.trim() || '/',
    mode: $('backup-nas-mode').value === 'snapshot' ? 'snapshot' : 'mirror',
    host: files.info && files.info.host ? files.info.host : undefined
  };
}

async function startBackup(event) {
  event.preventDefault();
  if (nasBackup.busy) return;
  const payload = backupPayload();
  if (!payload.paths.length) {
    showFieldMessage('backup-nas-error', '请至少选择一个备份来源。');
    return;
  }
  nasBackup.busy = true;
  buttonBusy('backup-nas-start', true, '提交中…');
  try {
    const result = await api('/api/nas/backup', payload);
    mergeNasJobs(result.job);
    $('backup-nas-dialog').close();
    toast('已开始备份，进度见传输任务。', 'success');
    files.drawer = true;
    renderFilesTransfers();
    ensureFilesPolling();
    revealFilesTransfers();
  } catch (error) {
    if (error.status === 401) { $('backup-nas-dialog').close(); showLogin(error.message); return; }
    showFieldMessage('backup-nas-error', error.message);
  } finally {
    nasBackup.busy = false;
    buttonBusy('backup-nas-start', false, '开始备份');
  }
}

function backupTask(job) {
  const done = job.state === 'done' || job.state === 'done_with_warnings';
  return {
    key: `nas:${job.id}`, kind: 'backup', name: job.name, state: job.state,
    sub: `${job.source} → ${str(job.nas_name) || 'NAS'} ${job.target || job.dest}${job.mode === 'snapshot' ? '（快照）' : ''}`,
    done: job.bytes_done, total: job.bytes_total, speed: job.speed, elapsed: job.elapsed, eta: job.eta,
    files: { done: job.files_done, total: job.files_total, skipped: job.files_skipped, failed: job.files_failed, retries: job.retries || 0, resumed: 0 },
    current: job.state === 'running' ? job.current : '',
    line: done && job.files_skipped ? `${job.files_skipped} 个文件与 NAS 上的相同，已跳过` : '',
    error: job.error, errors: job.errors || [],
    interrupted: job.interrupted === true,
    cancel: XFER_ACTIVE.has(job.state) ? () => cancelNasJob(job.id) : null,
    retry: ['failed', 'canceled'].includes(job.state) ? () => retryNasJob(job.id) : null
  };
}
