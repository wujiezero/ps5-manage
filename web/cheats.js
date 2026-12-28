'use strict';

/* ── 共用：NAS 目录选择器（金手指与存档备份共用） ────────────────────── */

const nasDirPicker = {
  nasId: '',
  nasName: '',
  path: '/',
  noteText: '',
  onPick: null,
  loading: false
};

function nasParentPath(path) {
  const clean = String(path || '/').replace(/\/+$/, '');
  if (!clean || clean === '/') return '/';
  const idx = clean.lastIndexOf('/');
  return idx <= 0 ? '/' : clean.slice(0, idx);
}

async function loadNasDirPicker(path) {
  const target = String(path || '/').trim() || '/';
  const list = $('nas-dir-picker-list');
  const errNode = $('nas-dir-picker-error');
  const noteNode = $('nas-dir-picker-note');
  if (!list) return;
  nasDirPicker.loading = true;
  errNode.hidden = true;
  noteNode.textContent = '正在读取 NAS 目录…';
  list.replaceChildren(makeElement('p', 'empty-state', '正在读取…'));
  try {
    const data = await api(`/api/nas/list?id=${encodeURIComponent(nasDirPicker.nasId)}&path=${encodeURIComponent(target)}`, undefined, 25000);
    nasDirPicker.path = data.path || target;
    $('nas-dir-picker-path').value = nasDirPicker.path;
    $('nas-dir-picker-up').disabled = nasDirPicker.path === '/';
    const dirs = (Array.isArray(data.entries) ? data.entries : []).filter((item) => item && item.dir);
    if (!dirs.length) {
      list.replaceChildren(makeElement('p', 'empty-state', '此目录下没有子文件夹；可直接点击「选择此目录」，或在上方输入新子目录名（备份时自动创建）。'));
    } else {
      const frag = document.createDocumentFragment();
      for (const dir of dirs) {
        const btn = makeElement('button', 'files-dest-item');
        btn.type = 'button';
        const folderIcon = makeIcon('i-folder');
        folderIcon.classList.add('folder');
        btn.append(folderIcon, makeElement('span', '', dir.name));
        btn.addEventListener('click', () => loadNasDirPicker(dir.path || `${nasDirPicker.path.replace(/\/$/, '')}/${dir.name}`));
        frag.append(btn);
      }
      list.replaceChildren(frag);
    }
    noteNode.textContent = nasDirPicker.noteText || `当前路径：${nasDirPicker.path}（可直接在上方输入框追加新的子目录名，备份时会自动创建）`;
  } catch (error) {
    if (error.status === 401) { showLogin(error.message); return; }
    // Configured default path might not exist yet — fall back to root once.
    if (target !== '/' && (error.status === 404 || /不存在|找不到|not found/i.test(error.message))) {
      nasDirPicker.path = target;
      $('nas-dir-picker-path').value = target;
      await loadNasDirPicker('/');
      $('nas-dir-picker-path').value = target;
      noteNode.textContent = nasDirPicker.noteText || `目录 ${target} 尚未创建（备份时会自动创建）；下方显示 NAS 根目录。`;
      return;
    }
    list.replaceChildren();
    errNode.textContent = error.message || '读取 NAS 目录失败。';
    errNode.hidden = false;
    noteNode.textContent = '';
  } finally {
    nasDirPicker.loading = false;
  }
}

function openNasDirPicker({ nasId, initialPath, onPick, title = '选择 NAS 备份目录', subtitle = '', noteText = '' }) {
  if (!nasId) {
    toast('请先选择一个 NAS 连接。', 'warning');
    return;
  }
  const conn = (nas.connections || []).find((c) => c.id === nasId);
  nasDirPicker.nasId = nasId;
  nasDirPicker.nasName = conn ? conn.name : nasId;
  nasDirPicker.noteText = noteText;
  nasDirPicker.path = String(initialPath || '/').trim() || '/';
  nasDirPicker.onPick = onPick;
  $('nas-dir-picker-title').textContent = title;
  $('nas-dir-picker-sub').textContent = subtitle || `NAS：${nasDirPicker.nasName}${conn && conn.write_checked && !conn.writable ? '（只读，仅可浏览）' : ''}`;
  $('nas-dir-picker-path').value = nasDirPicker.path;
  $('nas-dir-picker-error').hidden = true;
  $('nas-dir-picker-dialog').showModal();
  loadNasDirPicker(nasDirPicker.path);
}

function populateNasSelect(selectId, preferredId, { requireWritable = false } = {}) {
  const select = $(selectId);
  if (!select) return '';
  const list = Array.isArray(nas.connections) ? nas.connections : [];
  const current = preferredId || select.value || '';
  if (!list.length) {
    const opt = makeElement('option', '', '请先在「文件管理 → NAS 存储」添加 NAS');
    opt.value = '';
    select.replaceChildren(opt);
    select.value = '';
    return '';
  }
  const frag = document.createDocumentFragment();
  for (const conn of list) {
    const opt = document.createElement('option');
    opt.value = conn.id;
    const tag = !conn.write_checked ? '（检测中）' : conn.writable ? '' : '（只读）';
    opt.textContent = `${conn.name} · ${String(conn.protocol || '').toUpperCase()} ${conn.host}${tag}`;
    frag.append(opt);
  }
  select.replaceChildren(frag);
  const exists = list.some((c) => c.id === current);
  if (exists) {
    select.value = current;
  } else {
    const preferred = requireWritable ? (list.find((c) => c.writable) || list[0]) : list[0];
    select.value = preferred ? preferred.id : '';
  }
  return select.value;
}

/* ── 金手指管理 ─────────────────────────────────────────────────────── */

async function downloadZip(url, fallbackName, triggerButton) {
  if (!authenticated) return;
  const orig = triggerButton && triggerButton.textContent ? triggerButton.textContent : '';
  if (triggerButton) {
    triggerButton.disabled = true;
    if (triggerButton.querySelector && triggerButton.querySelector('.button-label')) buttonBusy(triggerButton, true, '下载中…');
    else triggerButton.textContent = '下载中…';
  }
  try {
    const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store' });
    if (!response.ok) {
      let data = null;
      try { data = await response.json(); } catch { data = null; }
      throw new ApiError(data && typeof data.error === 'string' ? data.error : '下载失败，请稍后重试。', response.status);
    }
    const blob = await response.blob();
    saveBlob(blob, backupFilename(response.headers.get('Content-Disposition'), fallbackName));
  } catch (error) {
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '下载失败。', 'error');
  } finally {
    if (triggerButton) {
      if (triggerButton.querySelector && triggerButton.querySelector('.button-label')) buttonBusy(triggerButton, false, orig || '下载');
      else { triggerButton.disabled = false; triggerButton.textContent = orig; }
    }
  }
}

const cheatsState = {
  loaded: false,
  loading: false,
  busy: false,
  configured: false,
  host: '',
  hosts: [],
  tab: 'console',
  games: [],
  totalFiles: 0,
  totalBytes: 0,
  installedKeys: new Set(),
  seq: 0,
  repoSeq: 0,
  nasSeq: 0,
  config: { nas_id: '', dest_path: '/ps5-cheats-backup', mode: 'zip', last_backup: null },
  repos: { loaded: false, loading: false, entries: [], total: 0, indexTotal: 0, truncated: false, failed: [], hint: '' },
  nasBackups: { loaded: false, loading: false, nas_id: '', nas_name: '', path: '', backups: [], has_mirror: false, mirror_formats: [] },
  deleteTarget: null
};

function resetCheatsPanel() {
  cheatsState.seq += 1;
  cheatsState.repoSeq += 1;
  cheatsState.nasSeq += 1;
  cheatsState.loaded = false;
  cheatsState.loading = false;
  cheatsState.busy = false;
  cheatsState.games = [];
  cheatsState.installedKeys = new Set();
  cheatsState.repos = { loaded: false, loading: false, entries: [], total: 0, indexTotal: 0, truncated: false, failed: [], hint: '' };
  cheatsState.nasBackups = { loaded: false, loading: false, nas_id: '', nas_name: '', path: '', backups: [], has_mirror: false, mirror_formats: [] };
  cheatsState.deleteTarget = null;
}

function renderCheatsNasControls() {
  const chosen = populateNasSelect('cheats-nas-select', cheatsState.config.nas_id, { requireWritable: true });
  if ($('cheats-nas-path') && !$('cheats-nas-path').value) {
    $('cheats-nas-path').value = cheatsState.config.dest_path || '/ps5-cheats-backup';
  }
  if ($('cheats-nas-mode') && cheatsState.config.mode) {
    $('cheats-nas-mode').value = cheatsState.config.mode;
  }
  const lastNode = $('cheats-last-backup');
  if (lastNode) {
    const lb = cheatsState.config.last_backup;
    if (lb && lb.at) {
      const modeLabel = lb.mode === 'mirror' ? '目录镜像' : 'ZIP 快照';
      lastNode.textContent = `上次备份：${formatTime(lb.at, true)} · ${asText(lb.nas_name)} · ${modeLabel} · ${lb.files || 0} 个文件 → ${asText(lb.path)}`;
    } else if (!chosen) {
      lastNode.textContent = '尚未添加 NAS 连接：请先到「文件管理 → NAS 存储」添加；保存后会自动检测写入权限。';
    } else {
      lastNode.textContent = '尚未向 NAS 备份过金手指。';
    }
  }
}

function setCheatsTab(tab) {
  cheatsState.tab = ['console', 'repos', 'nas'].includes(tab) ? tab : 'console';
  for (const btn of $$('[data-cheats-tab]')) {
    const active = btn.dataset.cheatsTab === cheatsState.tab;
    btn.setAttribute('aria-selected', String(active));
  }
  if ($('cheats-pane-console')) $('cheats-pane-console').hidden = cheatsState.tab !== 'console';
  if ($('cheats-pane-repos')) $('cheats-pane-repos').hidden = cheatsState.tab !== 'repos';
  if ($('cheats-pane-nas')) $('cheats-pane-nas').hidden = cheatsState.tab !== 'nas';
  if (cheatsState.tab === 'repos' && !cheatsState.repos.loaded && !cheatsState.repos.loading) {
    searchCheatRepos({ refresh: false });
  }
  if (cheatsState.tab === 'nas') {
    loadCheatsNasBackups();
  }
}

function renderCheatsConsole() {
  const container = $('cheats-console-list');
  if (!container) return;
  const hostBar = $('cheats-host-bar');
  if (hostBar) {
    hostBar.hidden = cheatsState.configured;
    if (!cheatsState.configured) {
      const sel = $('cheats-host-select');
      const hosts = cheatsState.hosts || [];
      if (sel) {
        if (hosts.length) {
          sel.replaceChildren(...hosts.map((ip) => {
            const opt = makeElement('option', '', ip);
            opt.value = ip;
            return opt;
          }));
        } else {
          const opt = makeElement('option', '', '请先到「PS5 主机」发现或添加主机');
          opt.value = '';
          sel.replaceChildren(opt);
        }
      }
      if ($('cheats-host-connect')) $('cheats-host-connect').disabled = !hosts.length;
    }
  }
  if ($('cheats-summary')) {
    $('cheats-summary').textContent = cheatsState.configured
      ? `主机 ${cheatsState.host} · 共 ${cheatsState.games.length} 个游戏 · ${cheatsState.totalFiles} 个金手指文件（${formatBytes(cheatsState.totalBytes)}）`
      : '尚未选择 PS5 主机；选择主机后即可管理 /data/etaHEN/cheats，或直接浏览社区库 / NAS 备份。';
  }
  if ($('cheats-download-all')) $('cheats-download-all').disabled = !cheatsState.configured || !cheatsState.totalFiles;

  if (!cheatsState.configured) {
    container.replaceChildren(makeElement('p', 'empty-state', '请先在上方选择并连接一台 PS5 主机。'));
    return;
  }
  const q = ($('cheats-console-search') ? $('cheats-console-search').value : '').trim().toLowerCase();
  const fmtFilter = ($('cheats-console-format') ? $('cheats-console-format').value : '').trim().toLowerCase();

  const visibleGames = [];
  for (const game of cheatsState.games) {
    const filesMatched = (game.files || []).filter((f) => {
      if (fmtFilter && f.format !== fmtFilter) return false;
      if (!q) return true;
      return matchesSearch(q, [game.name, game.title_id, f.name, f.version, f.format]);
    });
    if (filesMatched.length) visibleGames.push({ ...game, files: filesMatched });
  }

  if (!cheatsState.games.length) {
    container.replaceChildren(makeElement('p', 'empty-state', '主机 /data/etaHEN/cheats 中还没有金手指文件；可上传、从「在线社区库」一键安装，或从 NAS 恢复。'));
    return;
  }
  if (!visibleGames.length) {
    container.replaceChildren(makeElement('p', 'empty-state', '没有匹配当前筛选条件的金手指。'));
    return;
  }

  const frag = document.createDocumentFragment();
  for (const game of visibleGames) {
    const card = makeElement('article', 'cs-game-card');
    const head = makeElement('div', 'cs-game-head');
    const titleBox = makeElement('div', 'cs-game-title-box');
    const nameRow = makeElement('div', 'cs-game-name-row');
    nameRow.append(makeElement('strong', 'cs-game-name', game.name || game.title_id || '其他金手指'));
    if (game.title_id) nameRow.append(makeElement('span', 'tag mono', game.title_id));
    if (game.platform) nameRow.append(makeElement('span', 'tag', String(game.platform).toUpperCase()));
    titleBox.append(nameRow);
    const metaParts = [`${game.files.length} 个文件`, formatBytes(game.total_size)];
    if (game.versions && game.versions.length) metaParts.push(`版本 ${game.versions.join(' / ')}`);
    titleBox.append(makeElement('p', 'field-help', metaParts.join(' · ')));

    const actions = makeElement('div', 'cs-row-actions');
    if (game.title_id) {
      const bakBtn = makeElement('button', 'button button-secondary button-small', '备份到 NAS');
      bakBtn.type = 'button';
      bakBtn.addEventListener('click', () => backupCheatsToNas([game.title_id], bakBtn));
      const dlBtn = makeElement('button', 'button button-secondary button-small', '下载 ZIP');
      dlBtn.type = 'button';
      dlBtn.addEventListener('click', () => {
        downloadZip(`/api/cheats/download?title_id=${encodeURIComponent(game.title_id)}`, `cheats-${game.title_id}.zip`, dlBtn);
      });
      const delAllBtn = makeElement('button', 'button button-secondary button-small', '删除全部');
      delAllBtn.type = 'button';
      delAllBtn.dataset.tone = 'danger';
      delAllBtn.addEventListener('click', () => openCheatsDelete({
        title_id: game.title_id,
        label: `${game.name || game.title_id}（${game.title_id}）的全部 ${game.file_count || game.files.length} 个金手指文件`
      }));
      actions.append(bakBtn, dlBtn, delAllBtn);
    }
    head.append(titleBox, actions);
    card.append(head);

    const fileList = makeElement('ul', 'cs-file-list');
    for (const file of game.files) {
      const li = makeElement('li', 'cs-file-row');
      const info = makeElement('div', 'cs-file-info');
      info.append(
        makeElement('span', 'tag cs-fmt-tag', String(file.format || '').toUpperCase()),
        makeElement('span', 'mono cs-file-name', file.name),
        makeElement('span', 'field-help', `${file.version ? `v${file.version} · ` : ''}${formatBytes(file.size)}`)
      );
      const fileBtns = makeElement('div', 'cs-row-actions');
      const viewBtn = makeElement('button', 'button button-secondary button-small', '查看词条');
      viewBtn.type = 'button';
      viewBtn.addEventListener('click', () => openCheatDetail(file.path));
      const delBtn = makeElement('button', 'button button-secondary button-small', '删除');
      delBtn.type = 'button';
      delBtn.dataset.tone = 'danger';
      delBtn.addEventListener('click', () => openCheatsDelete({ path: file.path, label: file.name }));
      fileBtns.append(viewBtn, delBtn);
      li.append(info, fileBtns);
      fileList.append(li);
    }
    card.append(fileList);
    frag.append(card);
  }
  container.replaceChildren(frag);
}

async function loadCheats({ quiet = false } = {}) {
  if (cheatsState.loading) return;
  const reqEpoch = epoch;
  const seq = ++cheatsState.seq;
  cheatsState.loading = true;
  if (!quiet) buttonBusy('cheats-refresh', true, '刷新中…');
  if ($('cheats-error')) $('cheats-error').hidden = true;
  try {
    const data = await api('/api/cheats', undefined, 25000);
    if (reqEpoch !== epoch || seq !== cheatsState.seq) return;
    cheatsState.loaded = true;
    cheatsState.configured = Boolean(data.configured);
    cheatsState.host = data.host || '';
    cheatsState.hosts = Array.isArray(data.hosts) ? data.hosts : [];
    cheatsState.games = Array.isArray(data.games) ? data.games : [];
    cheatsState.totalFiles = Number(data.total_files || 0);
    cheatsState.totalBytes = Number(data.total_bytes || 0);
    cheatsState.installedKeys = new Set();
    for (const g of cheatsState.games) {
      for (const f of g.files || []) cheatsState.installedKeys.add(`${f.format}:${f.name}`);
    }
    if (data.config && typeof data.config === 'object') {
      cheatsState.config = data.config;
      if ($('cheats-nas-path')) $('cheats-nas-path').value = data.config.dest_path || '/ps5-cheats-backup';
      if ($('cheats-nas-mode')) $('cheats-nas-mode').value = data.config.mode || 'zip';
    }
    renderCheatsNasControls();
    renderCheatsConsole();
    if (cheatsState.repos.loaded) renderCheatsRepos();
  } catch (error) {
    if (reqEpoch !== epoch || seq !== cheatsState.seq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    if ($('cheats-error')) {
      $('cheats-error').textContent = error.message || '读取主机金手指失败。';
      $('cheats-error').hidden = false;
    }
  } finally {
    if (reqEpoch === epoch && seq === cheatsState.seq) {
      cheatsState.loading = false;
      buttonBusy('cheats-refresh', false, '刷新');
    }
  }
}

async function openCheatDetail(path) {
  const dialog = $('cheats-detail-dialog');
  $('cheats-detail-title').textContent = '正在读取金手指词条…';
  $('cheats-detail-meta').textContent = path;
  $('cheats-detail-note').hidden = true;
  $('cheats-detail-mods').replaceChildren(makeElement('li', 'empty-state', '正在读取…'));
  dialog.showModal();
  try {
    const info = await api(`/api/cheats/detail?path=${encodeURIComponent(path)}`, undefined, 20000);
    $('cheats-detail-title').textContent = info.game_name || info.title_id || info.filename;
    const meta = [info.filename, info.title_id, info.version ? `v${info.version}` : '', String(info.format || '').toUpperCase(), formatBytes(info.size)];
    if (info.credits) meta.push(`作者：${info.credits}`);
    $('cheats-detail-meta').textContent = meta.filter(Boolean).join(' · ');
    const note = $('cheats-detail-note');
    if (info.encrypted) {
      note.textContent = '此 .mc4 文件为加密二进制格式，无法在浏览器直接预览词条，可正常由 PS5 etaHEN 加载使用。';
      note.hidden = false;
    } else if (!info.mods || !info.mods.length) {
      note.textContent = '未解析到可显示的词条（文件格式可能不标准）。';
      note.hidden = false;
    } else {
      note.hidden = true;
    }
    const list = $('cheats-detail-mods');
    if (info.mods && info.mods.length) {
      const frag = document.createDocumentFragment();
      for (const mod of info.mods) {
        const li = makeElement('li', 'cs-mod-item');
        const head = makeElement('div', 'cs-mod-head');
        head.append(makeElement('strong', '', mod.name || '未命名词条'));
        const badges = makeElement('span', 'cs-mod-badges');
        if (mod.type) badges.append(makeElement('span', 'tag', mod.type));
        if (mod.patches) badges.append(makeElement('span', 'tag mono', `${mod.patches} 处补丁`));
        head.append(badges);
        li.append(head);
        if (mod.desc) li.append(makeElement('p', 'field-help', mod.desc));
        frag.append(li);
      }
      list.replaceChildren(frag);
    } else {
      list.replaceChildren();
    }
  } catch (error) {
    if (error.status === 401) { dialog.close(); showLogin(error.message); return; }
    $('cheats-detail-note').textContent = error.message || '读取失败。';
    $('cheats-detail-note').hidden = false;
    $('cheats-detail-mods').replaceChildren();
  }
}

function openCheatsDelete(target) {
  cheatsState.deleteTarget = target;
  $('cheats-delete-desc').textContent = `确认从主机删除 ${target.label}？删除后无法撤销（如有 NAS 备份可随时恢复）。`;
  $('cheats-delete-error').hidden = true;
  $('cheats-delete-dialog').showModal();
}

async function confirmCheatsDelete() {
  if (!cheatsState.deleteTarget || cheatsState.busy) return;
  cheatsState.busy = true;
  buttonBusy('cheats-delete-confirm', true, '删除中…');
  $('cheats-delete-error').hidden = true;
  try {
    const payload = cheatsState.deleteTarget.path
      ? { path: cheatsState.deleteTarget.path }
      : { title_id: cheatsState.deleteTarget.title_id };
    const res = await api('/api/cheats/delete', payload, 25000);
    $('cheats-delete-dialog').close();
    toast(`已删除 ${(res.deleted || []).length} 个金手指文件。`, 'success');
    await loadCheats({ quiet: true });
  } catch (error) {
    if (error.status === 401) { $('cheats-delete-dialog').close(); showLogin(error.message); return; }
    $('cheats-delete-error').textContent = error.message || '删除失败。';
    $('cheats-delete-error').hidden = false;
  } finally {
    cheatsState.busy = false;
    buttonBusy('cheats-delete-confirm', false, '确认删除');
  }
}

async function uploadCheatFile(file) {
  if (!file || cheatsState.busy) return;
  if (!cheatsState.configured) {
    toast('请先连接一台 PS5 主机再上传金手指。', 'warning');
    return;
  }
  cheatsState.busy = true;
  buttonBusy('cheats-upload-btn', true, '上传中…');
  try {
    const res = await apiRaw(`/api/cheats/upload?filename=${encodeURIComponent(file.name)}`, file);
    const count = Array.isArray(res.written) ? res.written.length : 1;
    toast(`已写入 ${count} 个金手指文件到 PS5；请在 etaHEN 中重新加载。`, 'success');
    await loadCheats({ quiet: true });
  } catch (error) {
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '上传金手指失败。', 'error');
  } finally {
    cheatsState.busy = false;
    buttonBusy('cheats-upload-btn', false, '上传金手指');
    if ($('cheats-upload-input')) $('cheats-upload-input').value = '';
  }
}

function renderCheatsRepos() {
  const tbody = $('cheats-repo-body');
  const status = $('cheats-repo-status');
  if (!tbody) return;
  const r = cheatsState.repos;
  if (status) {
    const parts = [`在线索引共 ${r.indexTotal} 条`, `匹配 ${r.total} 条${r.truncated ? `（仅显示前 ${r.entries.length} 条，请输入更精确关键字）` : ''}`];
    if (r.failed && r.failed.length) {
      parts.push(`部分仓库拉取失败：${r.failed.map((f) => f.name).join('、')}`);
    }
    if (r.hint) parts.push(r.hint);
    status.textContent = parts.join(' · ');
  }
  if (!r.entries.length) {
    tbody.replaceChildren(tableEmptyRow(6, r.loaded ? '没有找到匹配的社区金手指。' : '点击「搜索」加载社区金手指索引。'));
    return;
  }
  const frag = document.createDocumentFragment();
  for (const item of r.entries) {
    const tr = document.createElement('tr');
    const gameCell = document.createElement('td');
    gameCell.append(makeElement('strong', 'cs-cell-title', item.title_zh || item.game_title || item.title_id || '—'));
    if (item.title_id) {
      const sub = makeElement('div', 'cs-cell-sub');
      sub.append(makeElement('span', 'mono', item.title_id));
      if (item.platform) sub.append(document.createTextNode(` · ${String(item.platform).toUpperCase()}`));
      if (item.title_zh && item.game_title && item.game_title !== item.title_zh) {
        sub.append(document.createTextNode(` · ${item.game_title}`));
      }
      gameCell.append(sub);
    }
    const fileCell = makeElement('td', 'mono cs-wrap', item.filename);
    const verCell = makeElement('td', 'mono', item.version || '—');
    const fmtCell = document.createElement('td');
    fmtCell.append(makeElement('span', 'tag cs-fmt-tag', String(item.format || '').toUpperCase()));
    const repoCell = makeElement('td', '', item.repo_name || item.repo_id);
    const actCell = document.createElement('td');
    const installed = cheatsState.installedKeys.has(`${item.format}:${item.filename}`);
    const btn = makeElement('button', installed ? 'button button-secondary button-small' : 'button button-primary button-small', installed ? '已安装 · 覆盖' : '安装到 PS5');
    btn.type = 'button';
    btn.disabled = !cheatsState.configured;
    btn.addEventListener('click', () => installRepoCheat(item, btn));
    actCell.append(btn);
    tr.append(gameCell, fileCell, verCell, fmtCell, repoCell, actCell);
    frag.append(tr);
  }
  tbody.replaceChildren(frag);
}

async function searchCheatRepos({ refresh = false } = {}) {
  const reqEpoch = epoch;
  const seq = ++cheatsState.repoSeq;
  cheatsState.repos.loading = true;
  buttonBusy(refresh ? 'cheats-repo-refresh' : 'cheats-repo-go', true, refresh ? '刷新中…' : '搜索中…');
  if ($('cheats-repo-status')) $('cheats-repo-status').textContent = refresh ? '正在从 GitHub 社区仓库更新索引…' : '正在搜索社区金手指…';
  try {
    const params = new URLSearchParams();
    const q = ($('cheats-repo-search') ? $('cheats-repo-search').value : '').trim();
    const fmt = $('cheats-repo-format') ? $('cheats-repo-format').value : '';
    const repoId = $('cheats-repo-source') ? $('cheats-repo-source').value : '';
    const inst = Boolean($('cheats-repo-installed') && $('cheats-repo-installed').checked);
    if (q) params.set('q', q);
    if (fmt) params.set('format', fmt);
    if (repoId) params.set('repo', repoId);
    if (inst) params.set('installed_only', '1');
    if (refresh) params.set('refresh', '1');
    const data = await api(`/api/cheats/repos?${params.toString()}`, undefined, 45000);
    if (reqEpoch !== epoch || seq !== cheatsState.repoSeq) return;
    cheatsState.repos = {
      loaded: true,
      loading: false,
      entries: Array.isArray(data.entries) ? data.entries : [],
      total: Number(data.total || 0),
      indexTotal: Number(data.index_total || 0),
      truncated: Boolean(data.truncated),
      failed: Array.isArray(data.failed) ? data.failed : [],
      hint: data.hint || ''
    };
    renderCheatsRepos();
  } catch (error) {
    if (reqEpoch !== epoch || seq !== cheatsState.repoSeq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '搜索社区金手指失败。', 'error');
    if ($('cheats-repo-status')) $('cheats-repo-status').textContent = error.message || '搜索失败。';
  } finally {
    if (reqEpoch === epoch && seq === cheatsState.repoSeq) {
      cheatsState.repos.loading = false;
      buttonBusy('cheats-repo-go', false, '搜索');
      buttonBusy('cheats-repo-refresh', false, '刷新索引');
    }
  }
}

async function installRepoCheat(item, button) {
  if (!cheatsState.configured) {
    toast('请先连接一台 PS5 主机。', 'warning');
    return;
  }
  const orig = button.textContent;
  button.disabled = true;
  button.textContent = '安装中…';
  try {
    const res = await api('/api/cheats/install', {
      repo_id: item.repo_id,
      format: item.format,
      filename: item.filename
    }, 45000);
    toast(`已安装 ${item.filename}（${formatBytes(res.size)}）到 PS5；请在 etaHEN 重新加载。`, 'success');
    await loadCheats({ quiet: true });
  } catch (error) {
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '安装金手指失败。', 'error');
  } finally {
    if (button && button.isConnected) {
      button.disabled = !cheatsState.configured;
      button.textContent = cheatsState.installedKeys.has(`${item.format}:${item.filename}`) ? '已安装 · 覆盖' : orig;
    }
  }
}

async function saveCheatsNasConfig() {
  if (cheatsState.busy) return;
  cheatsState.busy = true;
  buttonBusy('cheats-nas-save-cfg', true, '保存中…');
  const nasId = $('cheats-nas-select') ? $('cheats-nas-select').value : '';
  const destPath = ($('cheats-nas-path') ? $('cheats-nas-path').value : '').trim() || '/ps5-cheats-backup';
  const mode = $('cheats-nas-mode') ? $('cheats-nas-mode').value : 'zip';
  try {
    const res = await api('/api/cheats/config', { nas_id: nasId, dest_path: destPath, mode });
    if (res.config) cheatsState.config = res.config;
    renderCheatsNasControls();
    toast('金手指 NAS 备份路径已保存。', 'success');
    if (cheatsState.tab === 'nas') loadCheatsNasBackups();
  } catch (error) {
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '保存配置失败。', 'error');
  } finally {
    cheatsState.busy = false;
    buttonBusy('cheats-nas-save-cfg', false, '保存设置');
  }
}

async function backupCheatsToNas(titleIds, triggerButton) {
  if (cheatsState.busy) return;
  const nasId = $('cheats-nas-select') ? $('cheats-nas-select').value : '';
  const destPath = ($('cheats-nas-path') ? $('cheats-nas-path').value : '').trim() || '/ps5-cheats-backup';
  const mode = $('cheats-nas-mode') ? $('cheats-nas-mode').value : 'zip';
  if (!nasId) {
    toast('请先在上方选择一个可写的 NAS 连接（只读连接无法备份，可在连接里点「测试连接」重新检测）。', 'warning');
    return;
  }
  if (!cheatsState.configured) {
    toast('请先连接一台 PS5 主机。', 'warning');
    return;
  }
  cheatsState.busy = true;
  const orig = triggerButton ? triggerButton.textContent : '';
  if (triggerButton) {
    if (triggerButton.id === 'cheats-nas-backup-all') buttonBusy(triggerButton, true, '备份中…');
    else { triggerButton.disabled = true; triggerButton.textContent = '备份中…'; }
  }
  try {
    const payload = { nas_id: nasId, dest_path: destPath, mode };
    if (Array.isArray(titleIds) && titleIds.length) payload.title_ids = titleIds;
    const res = await api('/api/cheats/backup', payload, 120000);
    toast(`已备份 ${res.files} 个金手指文件（${formatBytes(res.size)}）到 ${res.nas_name}:${res.target}`, 'success');
    await loadCheats({ quiet: true });
    if (cheatsState.tab === 'nas') await loadCheatsNasBackups();
  } catch (error) {
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '备份金手指到 NAS 失败。', 'error');
  } finally {
    cheatsState.busy = false;
    if (triggerButton) {
      if (triggerButton.id === 'cheats-nas-backup-all') buttonBusy(triggerButton, false, '备份全部到 NAS');
      else { triggerButton.disabled = false; triggerButton.textContent = orig; }
    }
  }
}

function renderCheatsNasBackups() {
  const tbody = $('cheats-nas-body');
  const mirrorCard = $('cheats-nas-mirror-card');
  const titleNode = $('cheats-nas-list-title');
  if (!tbody) return;
  const nb = cheatsState.nasBackups;
  if (titleNode) {
    titleNode.textContent = nb.nas_id
      ? `NAS：${nb.nas_name || nb.nas_id} · 路径 ${nb.path}`
      : '请先在上方选择 NAS 连接与备份路径。';
  }
  if (mirrorCard) {
    mirrorCard.hidden = !nb.has_mirror;
    if (nb.has_mirror && $('cheats-nas-mirror-info')) {
      $('cheats-nas-mirror-info').textContent = `在 ${nb.path} 下发现 ${(nb.mirror_formats || []).map((f) => f.toUpperCase()).join(' / ')} 镜像目录，可一键恢复全部文件到 PS5。`;
    }
  }
  if (!nb.backups.length) {
    tbody.replaceChildren(tableEmptyRow(5, nb.has_mirror ? '当前路径没有 ZIP 快照，但上方存在目录镜像备份可直接恢复。' : '所选 NAS 路径下还没有金手指备份。'));
    return;
  }
  const frag = document.createDocumentFragment();
  for (const item of nb.backups) {
    const tr = document.createElement('tr');
    tr.append(
      makeElement('td', 'mono cs-wrap', item.name),
      makeElement('td', 'mono', item.title_id || '全部金手指'),
      makeElement('td', 'mono', formatBytes(item.size)),
      makeElement('td', '', item.mtime ? formatTime(item.mtime, true) : '—')
    );
    const actCell = document.createElement('td');
    const btn = makeElement('button', 'button button-primary button-small', '恢复到 PS5');
    btn.type = 'button';
    btn.disabled = !cheatsState.configured;
    btn.addEventListener('click', () => restoreCheatsFromNas(nb.nas_id, item.path, 'zip', btn));
    actCell.append(btn);
    tr.append(actCell);
    frag.append(tr);
  }
  tbody.replaceChildren(frag);
}

async function loadCheatsNasBackups() {
  const nasId = $('cheats-nas-select') ? $('cheats-nas-select').value : '';
  const path = ($('cheats-nas-path') ? $('cheats-nas-path').value : '').trim() || '/ps5-cheats-backup';
  if (!nasId) {
    cheatsState.nasBackups = { loaded: true, loading: false, nas_id: '', nas_name: '', path, backups: [], has_mirror: false, mirror_formats: [] };
    renderCheatsNasBackups();
    return;
  }
  const reqEpoch = epoch;
  const seq = ++cheatsState.nasSeq;
  buttonBusy('cheats-nas-refresh', true, '读取中…');
  try {
    const data = await api(`/api/cheats/nas-backups?nas_id=${encodeURIComponent(nasId)}&path=${encodeURIComponent(path)}`, undefined, 30000);
    if (reqEpoch !== epoch || seq !== cheatsState.nasSeq) return;
    cheatsState.nasBackups = {
      loaded: true,
      loading: false,
      nas_id: data.nas_id || nasId,
      nas_name: data.nas_name || '',
      path: data.path || path,
      backups: Array.isArray(data.backups) ? data.backups : [],
      has_mirror: Boolean(data.has_mirror),
      mirror_formats: Array.isArray(data.mirror_formats) ? data.mirror_formats : []
    };
    renderCheatsNasBackups();
  } catch (error) {
    if (reqEpoch !== epoch || seq !== cheatsState.nasSeq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '读取 NAS 金手指备份失败。', 'error');
  } finally {
    if (reqEpoch === epoch && seq === cheatsState.nasSeq) {
      buttonBusy('cheats-nas-refresh', false, '刷新 NAS 备份');
    }
  }
}

async function restoreCheatsFromNas(nasId, nasPath, kind, triggerButton) {
  if (cheatsState.busy) return;
  if (!cheatsState.configured) {
    toast('请先连接一台 PS5 主机再恢复金手指。', 'warning');
    return;
  }
  cheatsState.busy = true;
  const orig = triggerButton ? triggerButton.textContent : '';
  if (triggerButton) {
    if (triggerButton.id === 'cheats-nas-restore-mirror') buttonBusy(triggerButton, true, '恢复中…');
    else { triggerButton.disabled = true; triggerButton.textContent = '恢复中…'; }
  }
  try {
    const res = await api('/api/cheats/restore', { nas_id: nasId, path: nasPath, kind }, 120000);
    toast(`已从 NAS 恢复 ${(res.written || []).length} 个金手指文件到 PS5；请在 etaHEN 重新加载。`, 'success');
    await loadCheats({ quiet: true });
  } catch (error) {
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '从 NAS 恢复金手指失败。', 'error');
  } finally {
    cheatsState.busy = false;
    if (triggerButton) {
      if (triggerButton.id === 'cheats-nas-restore-mirror') buttonBusy(triggerButton, false, '恢复镜像到 PS5');
      else { triggerButton.disabled = false; triggerButton.textContent = orig; }
    }
  }
}

function bindCheatsEvents() {
  if (!$('view-cheats')) return;
  // Shared NAS folder picker bindings
  $('nas-dir-picker-up').addEventListener('click', () => loadNasDirPicker(nasParentPath($('nas-dir-picker-path').value)));
  $('nas-dir-picker-go').addEventListener('click', () => loadNasDirPicker($('nas-dir-picker-path').value));
  $('nas-dir-picker-path').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') { event.preventDefault(); loadNasDirPicker($('nas-dir-picker-path').value); }
  });
  $('nas-dir-picker-cancel').addEventListener('click', () => $('nas-dir-picker-dialog').close());
  $('nas-dir-picker-choose').addEventListener('click', () => {
    const chosen = ($('nas-dir-picker-path').value || '/').trim() || '/';
    const cb = nasDirPicker.onPick;
    $('nas-dir-picker-dialog').close();
    if (typeof cb === 'function') cb(chosen);
  });

  // Cheats view bindings
  const cheatsTabs = $$('[data-cheats-tab]');
  for (const btn of cheatsTabs) {
    btn.addEventListener('click', () => setCheatsTab(btn.dataset.cheatsTab));
    btn.addEventListener('keydown', (event) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const idx = cheatsTabs.indexOf(btn);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? cheatsTabs.length - 1
        : (idx + (event.key === 'ArrowRight' ? 1 : -1) + cheatsTabs.length) % cheatsTabs.length;
      setCheatsTab(cheatsTabs[next].dataset.cheatsTab);
      cheatsTabs[next].focus();
    });
  }
  $('cheats-refresh').addEventListener('click', () => loadCheats());
  $('cheats-upload-btn').addEventListener('click', () => $('cheats-upload-input').click());
  $('cheats-upload-input').addEventListener('change', (event) => {
    const file = event.target.files && event.target.files[0];
    if (file) uploadCheatFile(file);
  });
  $('cheats-download-all').addEventListener('click', () => {
    downloadZip('/api/cheats/download', 'cheats-all.zip', $('cheats-download-all'));
  });
  $('cheats-host-connect').addEventListener('click', async () => {
    const host = $('cheats-host-select').value;
    if (!host) return;
    buttonBusy('cheats-host-connect', true, '连接中…');
    try {
      await api('/api/files/configure', { host });
      await loadCheats({ quiet: true });
      toast(`已连接主机 ${host}`, 'success');
    } catch (error) {
      if (error.status === 401) { showLogin(error.message); return; }
      toast(error.message || '连接主机失败。', 'error');
    } finally {
      buttonBusy('cheats-host-connect', false, '连接主机');
    }
  });
  $('cheats-console-search').addEventListener('input', renderCheatsConsole);
  $('cheats-console-format').addEventListener('change', renderCheatsConsole);
  $('cheats-repo-go').addEventListener('click', () => searchCheatRepos({ refresh: false }));
  $('cheats-repo-refresh').addEventListener('click', () => searchCheatRepos({ refresh: true }));
  $('cheats-repo-search').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') { event.preventDefault(); searchCheatRepos({ refresh: false }); }
  });
  $('cheats-repo-format').addEventListener('change', () => { if (cheatsState.repos.loaded) searchCheatRepos({ refresh: false }); });
  $('cheats-repo-source').addEventListener('change', () => { if (cheatsState.repos.loaded) searchCheatRepos({ refresh: false }); });
  $('cheats-repo-installed').addEventListener('change', () => searchCheatRepos({ refresh: false }));

  $('cheats-nas-browse').addEventListener('click', () => {
    openNasDirPicker({
      nasId: $('cheats-nas-select').value,
      initialPath: $('cheats-nas-path').value || '/ps5-cheats-backup',
      onPick: (picked) => {
        $('cheats-nas-path').value = picked;
        if (cheatsState.tab === 'nas') loadCheatsNasBackups();
      }
    });
  });
  if ($('cheats-nas-path')) {
    $('cheats-nas-path').addEventListener('keydown', (event) => {
      if (event.key === 'Enter') { event.preventDefault(); loadCheatsNasBackups(); }
    });
  }
  $('cheats-nas-save-cfg').addEventListener('click', saveCheatsNasConfig);
  $('cheats-nas-backup-all').addEventListener('click', () => backupCheatsToNas(null, $('cheats-nas-backup-all')));
  $('cheats-nas-select').addEventListener('change', () => { if (cheatsState.tab === 'nas') loadCheatsNasBackups(); });
  $('cheats-nas-refresh').addEventListener('click', loadCheatsNasBackups);
  $('cheats-nas-restore-mirror').addEventListener('click', () => {
    restoreCheatsFromNas(cheatsState.nasBackups.nas_id, cheatsState.nasBackups.path, 'mirror', $('cheats-nas-restore-mirror'));
  });
  $('cheats-detail-close').addEventListener('click', () => $('cheats-detail-dialog').close());
  $('cheats-delete-cancel').addEventListener('click', () => $('cheats-delete-dialog').close());
  $('cheats-delete-confirm').addEventListener('click', confirmCheatsDelete);
  $('cheats-delete-dialog').addEventListener('cancel', (event) => { if (cheatsState.busy) event.preventDefault(); });
  $('cheats-delete-dialog').addEventListener('close', () => { cheatsState.deleteTarget = null; });
}
