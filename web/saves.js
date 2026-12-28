'use strict';

/* ── 存档管理（PS5 / PS4 存档查看、跨用户复制、NAS 备份与安全恢复） ── */

const SAVES_POLL_MS = 1500;
const SAVES_AUTO_POLL_MS = 15000;
const SAVES_ACTIVE_STATES = new Set(['queued', 'running']);

const savesState = {
  loaded: false,
  loading: false,
  busy: false,
  configured: false,
  host: '',
  hosts: [],
  source: '',
  ftpAvailable: false,
  ftpPort: null,
  users: [],
  saves: [],
  totalBytes: 0,
  truncated: false,
  selected: new Set(),
  tab: 'console',
  config: {
    nas_id: '', dest_path: '/ps5-saves-backup', layout: 'by_game', keep: 5,
    auto: { enabled: false, on_game_close: true, schedule: 'off', time: '04:00', interval_hours: 6 }
  },
  autoStatus: null,
  nasBackups: { loaded: false, loading: false, nas_id: '', nas_name: '', path: '', backups: [] },
  jobs: [],
  hadActiveJob: false,
  jobsInFlight: false,
  seq: 0,
  nasSeq: 0,
  jobsSeq: 0,
  pollTimer: null,
  filesTarget: null,
  restoreTarget: null,
  copyTarget: null,
  deleteTarget: null
};

function stopSavesPolling() {
  if (savesState.pollTimer) {
    clearTimeout(savesState.pollTimer);
    savesState.pollTimer = null;
  }
}

function resetSavesPanel() {
  stopSavesPolling();
  savesState.seq += 1;
  savesState.nasSeq += 1;
  savesState.jobsSeq += 1;
  savesState.loaded = false;
  savesState.loading = false;
  savesState.busy = false;
  savesState.jobsInFlight = false;
  savesState.saves = [];
  savesState.users = [];
  savesState.selected.clear();
  savesState.jobs = [];
  savesState.hadActiveJob = false;
  savesState.autoStatus = null;
  savesState.nasBackups = { loaded: false, loading: false, nas_id: '', nas_name: '', path: '', backups: [] };
  savesState.filesTarget = null;
  savesState.restoreTarget = null;
  savesState.copyTarget = null;
  savesState.deleteTarget = null;
}

function savesFormatStamp(stamp) {
  const m = /^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})$/.exec(String(stamp || ''));
  return m ? `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}:${m[6]}` : asText(stamp);
}

function renderSavesNasControls() {
  populateNasSelect('saves-nas-select', savesState.config.nas_id, { requireWritable: true });
  if ($('saves-nas-path') && !$('saves-nas-path').value) {
    $('saves-nas-path').value = savesState.config.dest_path || '/ps5-saves-backup';
  }
  if ($('saves-nas-layout') && savesState.config.layout) {
    $('saves-nas-layout').value = savesState.config.layout;
  }
  if ($('saves-nas-keep') && savesState.config.keep) {
    $('saves-nas-keep').value = String(savesState.config.keep);
  }
  const auto = (savesState.config && savesState.config.auto) || {};
  if ($('saves-auto-enabled')) $('saves-auto-enabled').checked = Boolean(auto.enabled);
  if ($('saves-auto-close')) $('saves-auto-close').checked = auto.on_game_close !== false;
  if ($('saves-auto-schedule')) {
    $('saves-auto-schedule').value = auto.schedule === 'daily' || auto.schedule === 'interval'
      ? auto.schedule : 'off';
  }
  if ($('saves-auto-time')) $('saves-auto-time').value = auto.time || '04:00';
  if ($('saves-auto-interval')) $('saves-auto-interval').value = String(auto.interval_hours || 6);
  syncSavesAutoFields();
  renderSavesAutoStatus();
}

function syncSavesAutoFields() {
  const enabled = Boolean($('saves-auto-enabled') && $('saves-auto-enabled').checked);
  const schedule = $('saves-auto-schedule') ? $('saves-auto-schedule').value : 'off';
  if ($('saves-auto-close')) $('saves-auto-close').disabled = !enabled;
  if ($('saves-auto-schedule')) $('saves-auto-schedule').disabled = !enabled;
  if ($('saves-auto-time-group')) $('saves-auto-time-group').hidden = schedule !== 'daily';
  if ($('saves-auto-interval-group')) $('saves-auto-interval-group').hidden = schedule !== 'interval';
  if ($('saves-auto-time')) $('saves-auto-time').disabled = !enabled || schedule !== 'daily';
  if ($('saves-auto-interval')) $('saves-auto-interval').disabled = !enabled || schedule !== 'interval';
}

function renderSavesAutoStatus() {
  const node = $('saves-auto-status');
  if (!node) return;
  const status = savesState.autoStatus;
  if (!status || !status.enabled) {
    node.textContent = '自动备份未启用：启用后管家会在游戏退出或到达设定时间时自动备份到 NAS，并按「保留版本数」清理旧版本。';
    return;
  }
  const parts = [];
  if (status.host) parts.push(`主机 ${status.host}`);
  if (status.host_state === 'standby') parts.push('主机待机中');
  else if (status.probe_ok === false && status.host) parts.push('暂时连不上主机');
  else if (status.game_running) parts.push(`正在游玩 ${status.game_running}（退出后自动备份）`);
  else if (status.host) parts.push('当前未在游玩游戏');
  if (status.next_run) {
    parts.push(status.next_run_due
      ? '定时备份已到时间，等待主机空闲'
      : `下次定时备份 ${formatTime(status.next_run, true)}`);
  }
  if (status.pending) parts.push(`${status.pending} 个游戏退出备份等待中`);
  const last = status.last;
  if (last && last.at) {
    const reason = last.reason === 'game_close'
      ? `游戏退出${last.title_id ? ` · ${last.title_id}` : ''}` : '定时备份';
    const stateLabels = { queued: '已加入队列', skipped: '已跳过', error: '失败' };
    let line = `上次自动备份：${formatTime(last.at, true)} · ${reason} · ${stateLabels[last.state] || asText(last.state)}`;
    if (last.job_state) {
      const jobLabels = { queued: '排队中', running: '备份中', done: '已完成', failed: '失败', canceled: '已取消' };
      line += `（任务${jobLabels[last.job_state] || last.job_state}）`;
      if (last.job_state === 'done' && last.job_total) line += ` · ${last.job_total} 个存档`;
    }
    const error = last.error || last.job_error || '';
    if (error) line += ` · ${error}`;
    parts.push(line);
  } else {
    parts.push('尚无自动备份记录');
  }
  node.textContent = parts.join(' · ');
}

function setSavesTab(tab) {
  savesState.tab = tab === 'nas' ? 'nas' : 'console';
  for (const btn of $$('[data-saves-tab]')) {
    btn.setAttribute('aria-selected', String(btn.dataset.savesTab === savesState.tab));
  }
  if ($('saves-pane-console')) $('saves-pane-console').hidden = savesState.tab !== 'console';
  if ($('saves-pane-nas')) $('saves-pane-nas').hidden = savesState.tab !== 'nas';
  if (savesState.tab === 'nas') loadSavesNasBackups();
}

function savesVisibleList() {
  const q = ($('saves-console-search') ? $('saves-console-search').value : '').trim().toLowerCase();
  const user = $('saves-user-filter') ? $('saves-user-filter').value : '';
  const plat = $('saves-platform-filter') ? $('saves-platform-filter').value : '';
  return savesState.saves.filter((item) => {
    if (user && item.user_id !== user) return false;
    if (plat && item.kind !== plat) return false;
    if (!q) return true;
    return matchesSearch(q, [item.name, item.title_id, item.user_id, item.kind, item.path]);
  });
}

function updateSavesSelectionUi() {
  const visible = savesVisibleList();
  const count = savesState.selected.size;
  const visibleSelected = visible.filter((item) => savesState.selected.has(item.path)).length;
  const selAll = $('saves-select-all');
  if (selAll) {
    selAll.checked = visible.length > 0 && visibleSelected === visible.length;
    selAll.indeterminate = visibleSelected > 0 && visibleSelected < visible.length;
  }
  const selAllMobile = $('saves-select-all-mobile');
  if (selAllMobile) {
    selAllMobile.disabled = !visible.length;
    selAllMobile.textContent = visible.length > 0 && visibleSelected === visible.length ? '取消全选' : '全选';
  }
  if ($('saves-selected-count')) {
    $('saves-selected-count').textContent = count ? `已选 ${count} 个存档` : '';
  }
  if ($('saves-backup-selected')) {
    $('saves-backup-selected').disabled = !savesState.configured || !count;
  }
  if ($('saves-backup-all')) {
    $('saves-backup-all').disabled = !savesState.configured || !savesState.saves.length;
  }
}

function renderSavesHeader() {
  const hostSel = $('saves-host-select');
  if (hostSel) {
    const allHosts = Array.from(new Set([...(savesState.host ? [savesState.host] : []), ...(savesState.hosts || [])]));
    if (allHosts.length) {
      hostSel.replaceChildren(...allHosts.map((ip) => {
        const opt = makeElement('option', '', ip);
        opt.value = ip;
        return opt;
      }));
      if (savesState.host) hostSel.value = savesState.host;
    } else {
      const opt = makeElement('option', '', '尚未发现 PS5 主机');
      opt.value = '';
      hostSel.replaceChildren(opt);
    }
  }
  const chip = $('saves-transport-chip');
  const hint = $('saves-ftp-hint');
  if (chip && hint) {
    if (!savesState.configured) {
      chip.textContent = '未选择主机';
      chip.dataset.tone = 'neutral';
      hint.textContent = '选择主机后可读取存档；未连接时仍可查看 NAS 备份历史。';
    } else if (savesState.ftpAvailable) {
      chip.textContent = `已就绪 · ${savesState.source === 'usbnet' ? 'usbnet + ' : ''}FTP ${savesState.ftpPort}`;
      chip.dataset.tone = 'ok';
      hint.textContent = '支持备份到 NAS、下载 ZIP、查看文件、跨用户复制与安全恢复。';
    } else {
      chip.textContent = savesState.source === 'usbnet' ? '仅列表（未检测到 FTP）' : '未连接';
      chip.dataset.tone = 'warn';
      hint.textContent = '备份/恢复/查看文件需在 PS5 开启 FTP（etaHEN 内置 FTP 1337、zftpd 2120 或 ftpsrv 2121）。';
    }
  }
  if ($('saves-summary')) {
    $('saves-summary').textContent = savesState.configured
      ? `主机 ${savesState.host} · ${savesState.users.length} 个用户 · 共 ${savesState.saves.length} 个存档（${formatBytes(savesState.totalBytes)}）${savesState.truncated ? '（已截断）' : ''}`
      : '管理 PS5 / PS4 全部用户存档，支持批量备份到 NAS、保留历史版本与安全恢复。';
  }
  const userFilter = $('saves-user-filter');
  if (userFilter) {
    const prev = userFilter.value;
    const opts = [makeElement('option', '', '全部用户')];
    opts[0].value = '';
    for (const uid of savesState.users) {
      const o = makeElement('option', 'mono', uid);
      o.value = uid;
      opts.push(o);
    }
    userFilter.replaceChildren(...opts);
    userFilter.value = savesState.users.includes(prev) ? prev : '';
  }
  const datalist = $('saves-user-datalist');
  if (datalist) {
    datalist.replaceChildren(...savesState.users.map((uid) => {
      const o = document.createElement('option');
      o.value = uid;
      return o;
    }));
  }
}

function renderSavesConsole() {
  renderSavesHeader();
  const tbody = $('saves-console-body');
  if (!tbody) return;
  if (!savesState.configured) {
    tbody.replaceChildren(tableEmptyRow(7, '请先在「PS5 主机」发现/添加主机，或在上方选择 PS5 主机地址。'));
    updateSavesSelectionUi();
    return;
  }
  if (!savesState.saves.length) {
    tbody.replaceChildren(tableEmptyRow(7, '未在主机上发现游戏存档（或未开启 tom-ps5-usbnet / FTP）。'));
    updateSavesSelectionUi();
    return;
  }
  const visible = savesVisibleList();
  if (!visible.length) {
    tbody.replaceChildren(tableEmptyRow(7, '没有匹配当前筛选条件的存档。'));
    updateSavesSelectionUi();
    return;
  }
  const frag = document.createDocumentFragment();
  for (const item of visible) {
    const tr = document.createElement('tr');
    const checkCell = makeElement('td', 'check-cell');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = savesState.selected.has(item.path);
    cb.setAttribute('aria-label', `选择 ${item.name || item.title_id}（${item.user_id}）`);
    cb.addEventListener('change', () => {
      if (cb.checked) savesState.selected.add(item.path);
      else savesState.selected.delete(item.path);
      updateSavesSelectionUi();
    });
    checkCell.append(cb);

    const gameCell = document.createElement('td');
    gameCell.append(makeElement('strong', 'cs-cell-title', item.name || item.title_id));
    gameCell.append(makeElement('div', 'cs-cell-sub mono', item.title_id));

    const platCell = document.createElement('td');
    platCell.append(makeElement('span', 'tag', String(item.kind || '').toUpperCase()));

    const userCell = makeElement('td', 'mono', item.user_id);
    const sizeCell = makeElement('td', 'mono', formatBytes(item.size));

    const bakCell = document.createElement('td');
    if (item.last_backup && item.last_backup.at) {
      bakCell.append(makeElement('div', '', formatTime(item.last_backup.at, true)));
      bakCell.append(makeElement('div', 'cs-cell-sub', asText(item.last_backup.nas_name)));
    } else {
      bakCell.append(makeElement('span', 'field-help', '尚未备份'));
    }

    const actCell = document.createElement('td');
    const acts = makeElement('div', 'cs-row-actions');
    const bakBtn = makeElement('button', 'button button-primary button-small', '备份到 NAS');
    bakBtn.type = 'button';
    bakBtn.addEventListener('click', () => startSavesBackup([item.path]));

    const filesBtn = makeElement('button', 'button button-secondary button-small', '文件');
    filesBtn.type = 'button';
    filesBtn.addEventListener('click', () => openSaveFilesDialog(item));

    const dlBtn = makeElement('button', 'button button-secondary button-small', '下载');
    dlBtn.type = 'button';
    dlBtn.addEventListener('click', () => {
      downloadZip(`/api/saves/download?host=${encodeURIComponent(savesState.host)}&path=${encodeURIComponent(item.path)}`, `save-${item.title_id || 'backup'}.zip`, dlBtn);
    });

    const copyBtn = makeElement('button', 'button button-secondary button-small', '复制用户');
    copyBtn.type = 'button';
    copyBtn.addEventListener('click', () => openSaveCopyDialog(item));

    const delBtn = makeElement('button', 'button button-secondary button-small', '删除');
    delBtn.type = 'button';
    delBtn.dataset.tone = 'danger';
    delBtn.addEventListener('click', () => openSaveDeleteDialog(item));

    acts.append(bakBtn, filesBtn, dlBtn, copyBtn, delBtn);
    actCell.append(acts);
    tr.append(checkCell, gameCell, platCell, userCell, sizeCell, bakCell, actCell);
    frag.append(tr);
  }
  tbody.replaceChildren(frag);
  updateSavesSelectionUi();
}

async function loadSaves({ host = '', quiet = false } = {}) {
  const reqEpoch = epoch;
  const seq = ++savesState.seq;
  savesState.loading = true;
  if (!quiet) buttonBusy('saves-refresh', true, '刷新中…');
  if ($('saves-error')) $('saves-error').hidden = true;
  const targetHost = host || ($('saves-host-select') ? $('saves-host-select').value : '') || savesState.host;
  try {
    const qs = targetHost ? `?host=${encodeURIComponent(targetHost)}` : '';
    const data = await api(`/api/saves${qs}`, undefined, 35000);
    if (reqEpoch !== epoch || seq !== savesState.seq) return;
    savesState.loaded = true;
    savesState.configured = Boolean(data.configured);
    savesState.host = data.host || '';
    savesState.hosts = Array.isArray(data.hosts) ? data.hosts : [];
    savesState.source = data.source || '';
    savesState.ftpAvailable = Boolean(data.ftp_available);
    savesState.ftpPort = data.ftp_port || null;
    savesState.users = Array.isArray(data.users) ? data.users : [];
    savesState.saves = Array.isArray(data.saves) ? data.saves : [];
    savesState.totalBytes = Number(data.total_bytes || 0);
    savesState.truncated = Boolean(data.truncated);
    // Keep only still-existing selected paths
    const present = new Set(savesState.saves.map((s) => s.path));
    for (const p of Array.from(savesState.selected)) {
      if (!present.has(p)) savesState.selected.delete(p);
    }
    if (data.config && typeof data.config === 'object') {
      savesState.config = data.config;
      if ($('saves-nas-path')) $('saves-nas-path').value = data.config.dest_path || '/ps5-saves-backup';
      if ($('saves-nas-layout')) $('saves-nas-layout').value = data.config.layout || 'by_game';
      if ($('saves-nas-keep')) $('saves-nas-keep').value = String(data.config.keep || 5);
    }
    savesState.autoStatus = data.auto_status || null;
    renderSavesNasControls();
    renderSavesConsole();
  } catch (error) {
    if (reqEpoch !== epoch || seq !== savesState.seq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    if ($('saves-error')) {
      $('saves-error').textContent = error.message || '读取主机存档失败。';
      $('saves-error').hidden = false;
    }
    renderSavesHeader();
  } finally {
    if (reqEpoch === epoch && seq === savesState.seq) {
      savesState.loading = false;
      buttonBusy('saves-refresh', false, '刷新');
    }
  }
}

function renderSavesNasBackups() {
  const tbody = $('saves-nas-body');
  if (!tbody) return;
  const nb = savesState.nasBackups;
  const q = ($('saves-nas-search') ? $('saves-nas-search').value : '').trim().toLowerCase();
  const rows = (nb.backups || []).filter((b) => {
    if (!q) return true;
    return matchesSearch(q, [b.name, b.title_id, b.user_id, b.filename, b.kind]);
  });
  if (!nb.nas_id) {
    tbody.replaceChildren(tableEmptyRow(6, '请先在上方选择 NAS 连接与备份目录。'));
    return;
  }
  if (!rows.length) {
    tbody.replaceChildren(tableEmptyRow(6, nb.backups.length ? '没有匹配当前搜索条件的 NAS 备份。' : `在 ${nb.nas_name || nb.nas_id}:${nb.path} 下还没有找到存档备份。`));
    return;
  }
  const frag = document.createDocumentFragment();
  for (const item of rows) {
    const tr = document.createElement('tr');
    const gameCell = document.createElement('td');
    gameCell.append(makeElement('strong', 'cs-cell-title', item.name || item.title_id));
    gameCell.append(makeElement('div', 'cs-cell-sub mono', item.title_id));

    const platCell = document.createElement('td');
    platCell.append(makeElement('span', 'tag', String(item.kind || '').toUpperCase()));

    const userCell = makeElement('td', 'mono', item.user_id || '—');

    const timeCell = document.createElement('td');
    timeCell.append(makeElement('div', 'mono', savesFormatStamp(item.stamp)));
    if (item.before_restore) {
      timeCell.append(makeElement('span', 'tag cs-safety-tag', '恢复前保护副本'));
    }

    const sizeCell = makeElement('td', 'mono', formatBytes(item.size));

    const actCell = document.createElement('td');
    const btn = makeElement('button', 'button button-primary button-small', '恢复到 PS5');
    btn.type = 'button';
    btn.disabled = !savesState.configured;
    btn.addEventListener('click', () => openSaveRestoreDialog(item, nb.nas_id, nb.nas_name));
    actCell.append(btn);

    tr.append(gameCell, platCell, userCell, timeCell, sizeCell, actCell);
    frag.append(tr);
  }
  tbody.replaceChildren(frag);
}

async function loadSavesNasBackups() {
  const nasId = $('saves-nas-select') ? $('saves-nas-select').value : '';
  const path = ($('saves-nas-path') ? $('saves-nas-path').value : '').trim() || '/ps5-saves-backup';
  if (!nasId) {
    savesState.nasBackups = { loaded: true, loading: false, nas_id: '', nas_name: '', path, backups: [] };
    renderSavesNasBackups();
    return;
  }
  const reqEpoch = epoch;
  const seq = ++savesState.nasSeq;
  buttonBusy('saves-nas-refresh', true, '读取中…');
  try {
    const data = await api(`/api/saves/nas-backups?nas_id=${encodeURIComponent(nasId)}&path=${encodeURIComponent(path)}`, undefined, 35000);
    if (reqEpoch !== epoch || seq !== savesState.nasSeq) return;
    savesState.nasBackups = {
      loaded: true,
      loading: false,
      nas_id: data.nas_id || nasId,
      nas_name: data.nas_name || '',
      path: data.path || path,
      backups: Array.isArray(data.backups) ? data.backups : []
    };
    renderSavesNasBackups();
  } catch (error) {
    if (reqEpoch !== epoch || seq !== savesState.nasSeq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '读取 NAS 存档备份失败。', 'error');
  } finally {
    if (reqEpoch === epoch && seq === savesState.nasSeq) {
      buttonBusy('saves-nas-refresh', false, '刷新 NAS 备份');
    }
  }
}

async function saveSavesNasConfig() {
  if (savesState.busy) return;
  savesState.busy = true;
  buttonBusy('saves-nas-save-cfg', true, '保存中…');
  const nasId = $('saves-nas-select') ? $('saves-nas-select').value : '';
  const destPath = ($('saves-nas-path') ? $('saves-nas-path').value : '').trim() || '/ps5-saves-backup';
  const layout = $('saves-nas-layout') ? $('saves-nas-layout').value : 'by_game';
  const keep = Number($('saves-nas-keep') ? $('saves-nas-keep').value : 5) || 5;
  const auto = {
    enabled: Boolean($('saves-auto-enabled') && $('saves-auto-enabled').checked),
    on_game_close: Boolean($('saves-auto-close') ? $('saves-auto-close').checked : true),
    schedule: $('saves-auto-schedule') ? $('saves-auto-schedule').value : 'off',
    time: ($('saves-auto-time') ? $('saves-auto-time').value : '').trim() || '04:00',
    interval_hours: Number($('saves-auto-interval') ? $('saves-auto-interval').value : 6) || 6
  };
  try {
    const res = await api('/api/saves/config', { nas_id: nasId, dest_path: destPath, layout, keep, auto });
    if (res.config) savesState.config = res.config;
    if (res.auto_status) savesState.autoStatus = res.auto_status;
    renderSavesNasControls();
    toast('存档 NAS 备份策略已保存。', 'success');
    if (savesState.tab === 'nas') loadSavesNasBackups();
    refreshSavesJobs();
  } catch (error) {
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '保存配置失败。', 'error');
  } finally {
    savesState.busy = false;
    buttonBusy('saves-nas-save-cfg', false, '保存设置');
  }
}

async function startSavesBackup(paths) {
  if (savesState.busy) return;
  const nasId = $('saves-nas-select') ? $('saves-nas-select').value : '';
  const destPath = ($('saves-nas-path') ? $('saves-nas-path').value : '').trim() || '/ps5-saves-backup';
  const layout = $('saves-nas-layout') ? $('saves-nas-layout').value : 'by_game';
  const keep = Number($('saves-nas-keep') ? $('saves-nas-keep').value : 5) || 5;
  if (!nasId) {
    toast('请先在上方选择一个可写的 NAS 连接（只读连接无法备份，可在连接里点「测试连接」重新检测）。', 'warning');
    return;
  }
  if (!savesState.host) {
    toast('请先选择一台 PS5 主机。', 'warning');
    return;
  }
  if (!Array.isArray(paths) || !paths.length) {
    toast('请先勾选至少一个存档。', 'warning');
    return;
  }
  savesState.busy = true;
  try {
    await api('/api/saves/backup', {
      host: savesState.host,
      nas_id: nasId,
      dest_path: destPath,
      paths,
      layout,
      keep
    });
    toast(`已加入备份队列（${paths.length} 个存档）。`, 'info');
    await refreshSavesJobs();
  } catch (error) {
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '发起存档备份失败。', 'error');
  } finally {
    savesState.busy = false;
  }
}

function renderSavesJobs() {
  const panel = $('saves-jobs-panel');
  const list = $('saves-jobs-list');
  const sub = $('saves-jobs-sub');
  if (!panel || !list) return;
  const visible = (savesState.jobs || []).slice(0, 6);
  panel.hidden = !visible.length;
  if (!visible.length) return;
  const activeCount = visible.filter((j) => SAVES_ACTIVE_STATES.has(j.state)).length;
  if (sub) sub.textContent = activeCount ? `${activeCount} 个任务进行中` : `最近 ${visible.length} 条记录`;
  const stateLabels = { queued: '等待中', running: '进行中', done: '已完成', failed: '失败', canceled: '已取消' };
  const stateTones = { queued: 'neutral', running: 'accent', done: 'ok', failed: 'error', canceled: 'neutral' };

  const frag = document.createDocumentFragment();
  for (const job of visible) {
    const li = makeElement('li', 'cs-job-item');
    const top = makeElement('div', 'cs-job-top');
    top.append(makeElement('strong', '', job.name || job.kind));
    const chip = makeElement('span', 'state-chip', stateLabels[job.state] || job.state);
    chip.dataset.tone = stateTones[job.state] || 'neutral';
    top.append(chip);
    if (SAVES_ACTIVE_STATES.has(job.state)) {
      const cancelBtn = makeElement('button', 'button button-secondary button-small', '取消');
      cancelBtn.type = 'button';
      cancelBtn.addEventListener('click', () => cancelSavesJob(job.id));
      top.append(cancelBtn);
    }
    li.append(top);

    const detailParts = [];
    if (job.total > 1) detailParts.push(`进度 ${job.done || 0}/${job.total}${job.failed ? `（失败 ${job.failed}）` : ''}`);
    if (job.current) detailParts.push(job.current);
    if (job.bytes_done) detailParts.push(`已传输 ${formatBytes(job.bytes_done)}`);
    if (job.safety_path) detailParts.push(`已先保存保护副本：${job.safety_path}`);
    if (job.restored_path) detailParts.push(`已恢复至 ${job.restored_path}`);
    if (detailParts.length) li.append(makeElement('p', 'field-help', detailParts.join(' · ')));

    if (job.error) li.append(makeElement('p', 'field-error', job.error));
    else if (Array.isArray(job.errors) && job.errors.length) {
      li.append(makeElement('p', 'field-error', job.errors.slice(0, 2).join('；')));
    }
    if (SAVES_ACTIVE_STATES.has(job.state)) {
      const barWrap = makeElement('div', 'op-bar');
      const bar = document.createElement('span');
      const pct = job.total > 0 ? Math.min(100, Math.round(((job.done || 0) / job.total) * 100)) : 20;
      bar.style.width = `${Math.max(8, pct)}%`;
      barWrap.append(bar);
      li.append(barWrap);
    }
    frag.append(li);
  }
  list.replaceChildren(frag);
}

async function refreshSavesJobs() {
  if (savesState.jobsInFlight) return;
  stopSavesPolling();
  savesState.jobsInFlight = true;
  const reqEpoch = epoch;
  const seq = ++savesState.jobsSeq;
  try {
    const data = await api('/api/saves/jobs', undefined, 15000);
    if (reqEpoch !== epoch || seq !== savesState.jobsSeq) return;
    savesState.jobs = Array.isArray(data.jobs) ? data.jobs : [];
    if (data.auto_status) {
      savesState.autoStatus = data.auto_status;
      renderSavesAutoStatus();
    }
    renderSavesJobs();
    const hasActive = savesState.jobs.some((j) => SAVES_ACTIVE_STATES.has(j.state));
    if (savesState.hadActiveJob && !hasActive) {
      // A job just finished: refresh console saves and NAS backups.
      loadSaves({ quiet: true });
      if (savesState.tab === 'nas') loadSavesNasBackups();
    }
    savesState.hadActiveJob = hasActive;
    if ((hasActive || savesState.autoStatus?.enabled) && currentSection === 'saves' && authenticated && !(typeof document !== 'undefined' && document.hidden)) {
      savesState.pollTimer = setTimeout(refreshSavesJobs, hasActive ? SAVES_POLL_MS : SAVES_AUTO_POLL_MS);
    }
  } catch (error) {
    if (reqEpoch !== epoch || seq !== savesState.jobsSeq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    if ((savesState.hadActiveJob || savesState.autoStatus?.enabled) && currentSection === 'saves' && authenticated && !(typeof document !== 'undefined' && document.hidden)) {
      savesState.pollTimer = setTimeout(refreshSavesJobs, savesState.hadActiveJob ? SAVES_POLL_MS * 2 : SAVES_AUTO_POLL_MS);
    }
  } finally {
    if (seq === savesState.jobsSeq) savesState.jobsInFlight = false;
  }
}

async function cancelSavesJob(id) {
  try {
    await api('/api/saves/cancel', { id });
    toast('已请求取消任务。', 'info');
    refreshSavesJobs();
  } catch (error) {
    if (error.status === 401) { showLogin(error.message); return; }
    toast(error.message || '取消任务失败。', 'error');
  }
}

async function openSaveFilesDialog(item) {
  savesState.filesTarget = item;
  const dialog = $('saves-files-dialog');
  $('saves-files-title').textContent = `${item.name || item.title_id} · 存档文件`;
  $('saves-files-meta').textContent = `${item.path} · ${String(item.kind || '').toUpperCase()} · 用户 ${item.user_id}`;
  $('saves-files-error').hidden = true;
  $('saves-files-body').replaceChildren(tableEmptyRow(2, '正在通过 FTP 读取存档内文件…'));
  dialog.showModal();
  try {
    const data = await api(`/api/saves/files?host=${encodeURIComponent(savesState.host)}&path=${encodeURIComponent(item.path)}`, undefined, 25000);
    const list = Array.isArray(data.files) ? data.files : [];
    if (!list.length) {
      $('saves-files-body').replaceChildren(tableEmptyRow(2, '存档目录内没有文件。'));
      return;
    }
    const frag = document.createDocumentFragment();
    for (const f of list) {
      const tr = document.createElement('tr');
      tr.append(makeElement('td', 'mono cs-wrap', f.rel || f.name), makeElement('td', 'mono', formatBytes(f.size)));
      frag.append(tr);
    }
    $('saves-files-body').replaceChildren(frag);
  } catch (error) {
    if (error.status === 401) { dialog.close(); showLogin(error.message); return; }
    $('saves-files-body').replaceChildren();
    $('saves-files-error').textContent = error.message || '读取存档文件失败。';
    $('saves-files-error').hidden = false;
  }
}

function openSaveRestoreDialog(backup, nasId, nasName) {
  savesState.restoreTarget = { ...backup, nas_id: nasId, nas_name: nasName };
  $('saves-restore-meta').textContent = `${backup.name || backup.title_id}（${backup.title_id} · ${String(backup.kind || '').toUpperCase()}）· 来自 ${nasName || nasId}:${backup.path}`;
  $('saves-restore-user').value = backup.user_id || savesState.users[0] || '';
  $('saves-restore-safety').checked = true;
  $('saves-restore-error').hidden = true;
  $('saves-restore-dialog').showModal();
}

async function submitSaveRestore(event) {
  event.preventDefault();
  if (!savesState.restoreTarget || savesState.busy) return;
  const user = $('saves-restore-user').value.trim().toLowerCase();
  const safety = $('saves-restore-safety').checked;
  if (!/^[0-9a-f]{8}$/.test(user)) {
    $('saves-restore-error').textContent = '请输入有效的 8 位十六进制 PS5 用户 ID（例如 10000000）。';
    $('saves-restore-error').hidden = false;
    return;
  }
  savesState.busy = true;
  buttonBusy('saves-restore-confirm', true, '提交中…');
  $('saves-restore-error').hidden = true;
  try {
    await api('/api/saves/restore', {
      host: savesState.host,
      nas_id: savesState.restoreTarget.nas_id,
      path: savesState.restoreTarget.path,
      target_user: user,
      safety_backup: safety
    });
    $('saves-restore-dialog').close();
    toast('已启动存档恢复任务，可在上方查看实时进度。', 'info');
    await refreshSavesJobs();
  } catch (error) {
    if (error.status === 401) { $('saves-restore-dialog').close(); showLogin(error.message); return; }
    $('saves-restore-error').textContent = error.message || '发起恢复失败。';
    $('saves-restore-error').hidden = false;
  } finally {
    savesState.busy = false;
    buttonBusy('saves-restore-confirm', false, '开始恢复');
  }
}

function openSaveCopyDialog(item) {
  savesState.copyTarget = item;
  $('saves-copy-meta').textContent = `把 ${item.name || item.title_id}（${item.title_id}）从用户 ${item.user_id} 复制到另一个本地用户。`;
  const other = savesState.users.find((u) => u !== item.user_id) || '';
  $('saves-copy-user').value = other;
  $('saves-copy-error').hidden = true;
  $('saves-copy-dialog').showModal();
}

async function submitSaveCopy(event) {
  event.preventDefault();
  if (!savesState.copyTarget || savesState.busy) return;
  const targetUser = $('saves-copy-user').value.trim().toLowerCase();
  if (!/^[0-9a-f]{8}$/.test(targetUser)) {
    $('saves-copy-error').textContent = '目标用户 ID 必须是 8 位十六进制字符。';
    $('saves-copy-error').hidden = false;
    return;
  }
  if (targetUser === savesState.copyTarget.user_id) {
    $('saves-copy-error').textContent = '目标用户不能与原用户相同。';
    $('saves-copy-error').hidden = false;
    return;
  }
  savesState.busy = true;
  buttonBusy('saves-copy-confirm', true, '提交中…');
  $('saves-copy-error').hidden = true;
  try {
    await api('/api/saves/copy-user', {
      host: savesState.host,
      path: savesState.copyTarget.path,
      target_user: targetUser
    });
    $('saves-copy-dialog').close();
    toast('已加入跨用户复制队列。', 'info');
    await refreshSavesJobs();
  } catch (error) {
    if (error.status === 401) { $('saves-copy-dialog').close(); showLogin(error.message); return; }
    $('saves-copy-error').textContent = error.message || '复制失败。';
    $('saves-copy-error').hidden = false;
  } finally {
    savesState.busy = false;
    buttonBusy('saves-copy-confirm', false, '开始复制');
  }
}

function openSaveDeleteDialog(item) {
  savesState.deleteTarget = item;
  $('saves-delete-desc').textContent = `确认删除 ${item.name || item.title_id}（${item.title_id} · 用户 ${item.user_id} · ${formatBytes(item.size)}）？路径：${item.path}`;
  $('saves-delete-error').hidden = true;
  $('saves-delete-dialog').showModal();
}

async function confirmSaveDelete() {
  if (!savesState.deleteTarget || savesState.busy) return;
  savesState.busy = true;
  buttonBusy('saves-delete-confirm', true, '删除中…');
  $('saves-delete-error').hidden = true;
  try {
    await api('/api/saves/delete', { host: savesState.host, path: savesState.deleteTarget.path }, 120000);
    const removed = savesState.deleteTarget.path;
    $('saves-delete-dialog').close();
    savesState.selected.delete(removed);
    toast('主机存档已删除。', 'success');
    await loadSaves({ quiet: true });
  } catch (error) {
    if (error.status === 401) { $('saves-delete-dialog').close(); showLogin(error.message); return; }
    $('saves-delete-error').textContent = error.message || '删除存档失败。';
    $('saves-delete-error').hidden = false;
  } finally {
    savesState.busy = false;
    buttonBusy('saves-delete-confirm', false, '确认删除');
  }
}

function bindSavesEvents() {
  if (!$('view-saves')) return;
  const savesTabs = $$('[data-saves-tab]');
  for (const btn of savesTabs) {
    btn.addEventListener('click', () => setSavesTab(btn.dataset.savesTab));
    btn.addEventListener('keydown', (event) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const idx = savesTabs.indexOf(btn);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? savesTabs.length - 1
        : (idx + (event.key === 'ArrowRight' ? 1 : -1) + savesTabs.length) % savesTabs.length;
      setSavesTab(savesTabs[next].dataset.savesTab);
      savesTabs[next].focus();
    });
  }
  $('saves-refresh').addEventListener('click', () => { loadSaves(); refreshSavesJobs(); });
  $('saves-host-select').addEventListener('change', () => {
    const ip = $('saves-host-select').value;
    if (ip) loadSaves({ host: ip });
  });
  $('saves-backup-selected').addEventListener('click', () => startSavesBackup(Array.from(savesState.selected)));
  $('saves-backup-all').addEventListener('click', () => startSavesBackup(savesState.saves.map((s) => s.path)));

  $('saves-nas-browse').addEventListener('click', () => {
    openNasDirPicker({
      nasId: $('saves-nas-select').value,
      initialPath: $('saves-nas-path').value || '/ps5-saves-backup',
      onPick: (picked) => {
        $('saves-nas-path').value = picked;
        if (savesState.tab === 'nas') loadSavesNasBackups();
      }
    });
  });
  if ($('saves-nas-path')) {
    $('saves-nas-path').addEventListener('keydown', (event) => {
      if (event.key === 'Enter') { event.preventDefault(); loadSavesNasBackups(); }
    });
  }
  $('saves-nas-save-cfg').addEventListener('click', saveSavesNasConfig);
  $('saves-nas-select').addEventListener('change', () => { if (savesState.tab === 'nas') loadSavesNasBackups(); });
  $('saves-nas-refresh').addEventListener('click', loadSavesNasBackups);
  $('saves-auto-enabled').addEventListener('change', syncSavesAutoFields);
  $('saves-auto-schedule').addEventListener('change', syncSavesAutoFields);

  $('saves-console-search').addEventListener('input', renderSavesConsole);
  $('saves-user-filter').addEventListener('change', renderSavesConsole);
  $('saves-platform-filter').addEventListener('change', renderSavesConsole);
  $('saves-select-all').addEventListener('change', (event) => {
    const checked = event.target.checked;
    for (const item of savesVisibleList()) {
      if (checked) savesState.selected.add(item.path);
      else savesState.selected.delete(item.path);
    }
    renderSavesConsole();
  });
  if ($('saves-select-all-mobile')) {
    $('saves-select-all-mobile').addEventListener('click', () => {
      const visible = savesVisibleList();
      const allSelected = visible.length > 0 && visible.every((item) => savesState.selected.has(item.path));
      for (const item of visible) {
        if (allSelected) savesState.selected.delete(item.path);
        else savesState.selected.add(item.path);
      }
      renderSavesConsole();
    });
  }
  $('saves-nas-search').addEventListener('input', renderSavesNasBackups);

  $('saves-files-close').addEventListener('click', () => $('saves-files-dialog').close());
  $('saves-files-download').addEventListener('click', () => {
    if (!savesState.filesTarget) return;
    downloadZip(`/api/saves/download?host=${encodeURIComponent(savesState.host)}&path=${encodeURIComponent(savesState.filesTarget.path)}`, `save-${savesState.filesTarget.title_id || 'backup'}.zip`, $('saves-files-download'));
  });
  $('saves-restore-form').addEventListener('submit', submitSaveRestore);
  $('saves-restore-cancel').addEventListener('click', () => $('saves-restore-dialog').close());
  $('saves-restore-dialog').addEventListener('cancel', (event) => { if (savesState.busy) event.preventDefault(); });
  $('saves-restore-dialog').addEventListener('close', () => { savesState.restoreTarget = null; });

  $('saves-copy-form').addEventListener('submit', submitSaveCopy);
  $('saves-copy-cancel').addEventListener('click', () => $('saves-copy-dialog').close());
  $('saves-copy-dialog').addEventListener('cancel', (event) => { if (savesState.busy) event.preventDefault(); });
  $('saves-copy-dialog').addEventListener('close', () => { savesState.copyTarget = null; });

  $('saves-delete-cancel').addEventListener('click', () => $('saves-delete-dialog').close());
  $('saves-delete-confirm').addEventListener('click', confirmSaveDelete);
  $('saves-delete-dialog').addEventListener('cancel', (event) => { if (savesState.busy) event.preventDefault(); });
  $('saves-delete-dialog').addEventListener('close', () => { savesState.deleteTarget = null; });
}
