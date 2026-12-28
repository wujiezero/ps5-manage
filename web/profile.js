'use strict';

/* ── PS5 账号离线激活与假登录 PSN（复刻 ps5upload Accounts + NpSignIn） ─ */

const ps5ProfileState = {
  host: '',
  loading: false,
  busy: false,
  data: null,
  error: '',
  notice: '',
  seq: 0,
  renderKey: ''
};

function resetPs5ProfilePanel() {
  ps5ProfileState.seq += 1;
  ps5ProfileState.host = '';
  ps5ProfileState.loading = false;
  ps5ProfileState.busy = false;
  ps5ProfileState.data = null;
  ps5ProfileState.error = '';
  ps5ProfileState.notice = '';
  ps5ProfileState.renderKey = '';
  const regionSelect = $('ps5-np-region');
  if (regionSelect) {
    delete regionSelect.dataset.userPicked;
    regionSelect.value = '';
  }
}

function ps5ProfileReadinessText(data) {
  if (!data || !data.readiness) return { tone: 'neutral', text: '正在读取主机账号状态…' };
  const r = data.readiness;
  if (r.kind === 'no_user') {
    return { tone: 'warn', text: '主机当前未登录本地用户：请在 PS5 上登录目标本地用户后点「刷新账号」。' };
  }
  if (r.kind === 'no_slot') {
    return { tone: 'warn', text: `未在注册表中找到与用户 ${asText(r.username)} 匹配的账号槽位。` };
  }
  if (r.kind === 'not_activated') {
    return { tone: 'warn', text: `步骤 1：用户 ${asText(r.username)}（槽位 ${r.slot}）尚未激活 Account ID，请先在下方槽位表点「离线激活」。` };
  }
  if (r.kind === 'signed_in') {
    const np = data.np_state || {};
    return { tone: 'ok', text: `已完成假登录数据写入：${asText(r.username)}（槽位 ${r.slot} · online_id=${asText(np.online_id)} · auth.dat 已就绪）。若刚执行过假登录，请重启 PS5 后点击主机卡片的「配对唤醒」。` };
  }
  return { tone: 'ok', text: `步骤 2 就绪：用户 ${asText(r.username)}（槽位 ${r.slot}）已离线激活，可执行「备份并假登录 PSN」。` };
}

function renderPs5Account(host, options = {}) {
  const panel = $('ps5-panel-account');
  if (!panel) return;
  const ip = host ? host.ip : '';
  if (!ip) return;
  if (ps5ProfileState.host !== ip && !ps5ProfileState.loading && host.online) {
    loadPs5Profile(ip, { quiet: Boolean(options.quiet) });
  }
  renderPs5AccountBody(host);
}

function renderPs5AccountBody(host) {
  const data = ps5ProfileState.data;
  const errNode = $('ps5-account-error');
  const noteNode = $('ps5-account-notice');
  const readyNode = $('ps5-account-readiness');
  const regionWarnNode = $('ps5-account-region-warn');
  const slotWarnNode = $('ps5-account-slot-warn');
  const noBakNode = $('ps5-account-no-backup');
  const slotsBody = $('ps5-account-slots-body');
  const payloadInfo = $('ps5-np-payload-info');
  const regionSelect = $('ps5-np-region');
  const npFacts = $('ps5-np-facts');
  const signinBtn = $('ps5-np-signin');
  const undoBtn = $('ps5-np-undo');
  if (!slotsBody) return;

  const nextKey = JSON.stringify([
    host ? host.ip : '',
    Boolean(host && host.online),
    host && Array.isArray(host.installed) ? host.installed.some(name => /syslang/i.test(String(name || ''))) : false,
    ps5ProfileState.loading,
    ps5ProfileState.busy,
    ps5ProfileState.error,
    ps5ProfileState.notice,
    data
  ]);
  if (nextKey === ps5ProfileState.renderKey) return;
  ps5ProfileState.renderKey = nextKey;

  if (errNode) {
    errNode.textContent = ps5ProfileState.error || '';
    errNode.hidden = !ps5ProfileState.error;
  }
  if (noteNode) {
    noteNode.textContent = ps5ProfileState.notice || '';
    noteNode.hidden = !ps5ProfileState.notice;
  }

  const ready = ps5ProfileReadinessText(data);
  if (readyNode) {
    readyNode.textContent = !host || !host.online ? '主机离线，无法读取账号信息。' : ready.text;
    readyNode.dataset.tone = !host || !host.online ? 'neutral' : ready.tone;
  }
  const hasSyslang = Boolean(
    host && Array.isArray(host.installed)
    && host.installed.some(name => /syslang/i.test(String(name || '')))
  );
  if (regionSelect && hasSyslang && !regionSelect.dataset.userPicked) {
    regionSelect.value = 'jp';
  }
  if (regionWarnNode) {
    if (hasSyslang) {
      regionWarnNode.textContent = '检测到主机安装了 syslang 改语言插件（常见于日版锁区/锁日语主机）：请务必将假登录地区设为「日本 jp」（已自动选中），否则写入非日区信息后重启可能导致该本地账号被 PS5 系统清除。如重启后账号仍消失，请临时关闭 syslang 自启，在原日文语言下激活并假登录一次即可。';
      regionWarnNode.hidden = false;
    } else {
      regionWarnNode.textContent = '';
      regionWarnNode.hidden = true;
    }
  }
  if (slotWarnNode) {
    slotWarnNode.textContent = data && data.slot_warning ? data.slot_warning : '';
    slotWarnNode.hidden = !(data && data.slot_warning);
  }
  if (noBakNode) {
    noBakNode.hidden = !(data && data.undo === 'no_backup');
  }

  // Payload / native engine readiness
  const payload = data && data.payload ? data.payload : null;
  const hasNative = Boolean(data && data.native_signin);
  if (payloadInfo) {
    if (hasNative && payload && payload.available) {
      const src = payload.source === 'github' ? 'GitHub 已下载' : payload.source === 'repo' ? '插件仓库' : '已上传';
      payloadInfo.textContent = `原生假登录已就绪（tom-ps5-usbnet 0.4.4+，兼容 FW 12.20+）· 已附带签名载荷 ${payload.filename}（${formatBytes(payload.size)} · ${src}）`;
    } else if (hasNative) {
      payloadInfo.textContent = '原生假登录已就绪（tom-ps5-usbnet 0.4.4+，兼容 FW 12.20+）；可选下载 np-fake-signin-ps5.elf 以附带签名 auth.dat。';
    } else if (payload && payload.available) {
      const src = payload.source === 'github' ? 'GitHub 已下载' : payload.source === 'repo' ? '插件仓库' : '已上传';
      payloadInfo.textContent = `载荷已就绪：${payload.filename}（${formatBytes(payload.size)} · ${src}）`;
    } else {
      payloadInfo.textContent = '服务器上尚无 np-fake-signin-ps5.elf：点击「从 GitHub 下载」或上传自行下载的 PS5 版 .elf（或将主机 tom-ps5-usbnet 更新到 0.4.4+）。';
    }
  }

  // NP facts summary
  if (npFacts) {
    const np = data && data.np_state ? data.np_state : null;
    if (np) {
      const items = [
        `slot=${np.slot}`,
        `uid=${asText(np.uid_hex)}`,
        `online_id=${np.online_id ? np.online_id : '空'}`,
        `auth.dat=${np.auth_dat ? '有' : '无'}`,
        `config.dat=${np.config_dat ? '有' : '无'}`,
        `备份=${np.backup ? '已保存' : '无'}`
      ];
      if (np.login_flag !== null && np.login_flag !== undefined) items.push(`login_flag=0x${(np.login_flag >>> 0).toString(16)}`);
      npFacts.textContent = `NP 状态：${items.join(' · ')}`;
    } else {
      npFacts.textContent = 'NP 状态：尚未读取。';
    }
  }

  const canSignIn = Boolean(
    host && host.online && data && data.readiness
    && (data.readiness.kind === 'ready' || data.readiness.kind === 'signed_in')
    && (hasNative || (payload && payload.available)) && !ps5ProfileState.busy
  );
  if (signinBtn) signinBtn.disabled = !canSignIn;
  if (undoBtn) {
    undoBtn.hidden = !(data && data.undo === 'restore');
    undoBtn.disabled = !host || !host.online || ps5ProfileState.busy;
  }

  // Account slots table
  const slots = data && Array.isArray(data.slots) ? data.slots : [];
  if (!host || !host.online) {
    slotsBody.replaceChildren(tableEmptyRow(5, '主机离线。'));
    return;
  }
  if (ps5ProfileState.loading && !data) {
    slotsBody.replaceChildren(tableEmptyRow(5, '正在读取主机注册表账号槽位…'));
    return;
  }
  if (!slots.length) {
    slotsBody.replaceChildren(tableEmptyRow(5, ps5ProfileState.error ? '无法读取账号槽位（请先将主机上的 tom-ps5-usbnet 更新到 0.4.3+）。' : '未发现本地账号槽位。'));
    return;
  }
  const frag = document.createDocumentFragment();
  for (const slot of slots) {
    const tr = document.createElement('tr');
    const slotCell = makeElement('td', 'mono', `#${slot.slot}`);
    const nameCell = document.createElement('td');
    nameCell.append(makeElement('strong', 'cs-cell-title', asText(slot.name)));
    if (data.username && slot.name === data.username) {
      nameCell.append(makeElement('span', 'tag', '当前前台用户'));
    }

    const idCell = document.createElement('td');
    const zero = !slot.id || /^0x0+$/i.test(String(slot.id));
    idCell.append(makeElement('div', 'mono', zero ? '—（未分配）' : slot.id));
    if (slot.id_b64) {
      idCell.append(makeElement('div', 'cs-cell-sub mono', `Base64: ${slot.id_b64}`));
    }

    const statusCell = document.createElement('td');
    const chip = makeElement('span', 'state-chip', slot.activated ? (slot.offline_activated ? '已离线激活' : '已激活') : '未激活');
    chip.dataset.tone = slot.activated ? 'ok' : 'warn';
    statusCell.append(chip);

    const actCell = document.createElement('td');
    const rowActs = makeElement('div', 'cs-row-actions');
    const actBtn = makeElement('button', slot.activated ? 'button button-secondary button-small' : 'button button-primary button-small', slot.activated ? '重设激活' : '离线激活');
    actBtn.type = 'button';
    actBtn.disabled = ps5ProfileState.busy;
    actBtn.addEventListener('click', () => activatePs5Slot(host.ip, slot));
    rowActs.append(actBtn);

    if (slot.id_b64) {
      const copyBtn = makeElement('button', 'button button-secondary button-small', '复制 Base64');
      copyBtn.type = 'button';
      copyBtn.addEventListener('click', () => copyText(slot.id_b64, '已复制 Base64 Account ID。'));
      rowActs.append(copyBtn);
    }
    if (slot.activated) {
      const clrBtn = makeElement('button', 'button button-secondary button-small', '清除');
      clrBtn.type = 'button';
      clrBtn.dataset.tone = 'danger';
      clrBtn.disabled = ps5ProfileState.busy;
      clrBtn.addEventListener('click', () => clearPs5Slot(host.ip, slot));
      rowActs.append(clrBtn);
    }
    actCell.append(rowActs);
    tr.append(slotCell, nameCell, idCell, statusCell, actCell);
    frag.append(tr);
  }
  slotsBody.replaceChildren(frag);
}

async function loadPs5Profile(ip, { quiet = false } = {}) {
  const targetIp = ip || ps5SelectedIp;
  if (!targetIp || ps5ProfileState.loading) return;
  const reqEpoch = epoch;
  const seq = ++ps5ProfileState.seq;
  ps5ProfileState.host = targetIp;
  ps5ProfileState.loading = true;
  ps5ProfileState.error = '';
  if (!quiet) buttonBusy('ps5-account-refresh', true, '刷新中…');
  renderPs5AccountBody(ps5SelectedHost());
  try {
    const data = await api(`/api/ps5/profile?ip=${encodeURIComponent(targetIp)}`, undefined, 20000);
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq || (ps5SelectedIp && ps5SelectedIp !== targetIp)) return;
    ps5ProfileState.data = data;
    ps5ProfileState.error = data.ok === false && data.error ? data.error : '';
  } catch (error) {
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    ps5ProfileState.error = error.message || '读取主机账号信息失败。';
  } finally {
    if (reqEpoch === epoch && seq === ps5ProfileState.seq) {
      ps5ProfileState.loading = false;
      buttonBusy('ps5-account-refresh', false, '刷新账号');
      renderPs5AccountBody(ps5SelectedHost());
    }
  }
}

async function activatePs5Slot(ip, slot) {
  if (ps5ProfileState.busy) return;
  const customInput = $('ps5-account-custom-id') ? $('ps5-account-custom-id').value.trim() : '';
  if (slot.activated && !window.confirm(`槽位 #${slot.slot}（${slot.name}）已有 Account ID（${slot.id}）。改写已有账号 ID 可能导致该账号旧存档无法读取，确认继续？`)) {
    return;
  }
  const reqEpoch = epoch;
  const seq = ++ps5ProfileState.seq;
  ps5ProfileState.busy = true;
  ps5ProfileState.error = '';
  ps5ProfileState.notice = '';
  renderPs5AccountBody(ps5SelectedHost());
  try {
    const res = await api('/api/ps5/profile/activate', { ip, slot: slot.slot, id: customInput }, 25000);
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq || ps5SelectedIp !== ip) return;
    if (res.profile) ps5ProfileState.data = res.profile;
    ps5ProfileState.notice = `槽位 #${slot.slot}（${slot.name}）离线激活成功！Account ID：${res.id}（Base64: ${res.id_b64}）。现在可点击下方「备份并假登录 PSN」。`;
    toast('离线激活成功。', 'success');
  } catch (error) {
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    ps5ProfileState.error = error.message || '离线激活失败。';
    toast(ps5ProfileState.error, 'error');
  } finally {
    if (reqEpoch === epoch && seq === ps5ProfileState.seq) {
      ps5ProfileState.busy = false;
      renderPs5AccountBody(ps5SelectedHost());
    }
  }
}

async function clearPs5Slot(ip, slot) {
  if (ps5ProfileState.busy) return;
  if (!window.confirm(`确认清除槽位 #${slot.slot}（${slot.name}）的离线激活（Account ID 归零）？`)) return;
  const reqEpoch = epoch;
  const seq = ++ps5ProfileState.seq;
  ps5ProfileState.busy = true;
  ps5ProfileState.error = '';
  ps5ProfileState.notice = '';
  renderPs5AccountBody(ps5SelectedHost());
  try {
    const res = await api('/api/ps5/profile/clear', { ip, slot: slot.slot }, 25000);
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq || ps5SelectedIp !== ip) return;
    if (res.profile) ps5ProfileState.data = res.profile;
    toast(`已清除槽位 #${slot.slot} 激活。`, 'success');
  } catch (error) {
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    ps5ProfileState.error = error.message || '清除激活失败。';
    toast(ps5ProfileState.error, 'error');
  } finally {
    if (reqEpoch === epoch && seq === ps5ProfileState.seq) {
      ps5ProfileState.busy = false;
      renderPs5AccountBody(ps5SelectedHost());
    }
  }
}

async function fetchNpSigninPayload() {
  if (ps5ProfileState.busy) return;
  const reqEpoch = epoch;
  const seq = ++ps5ProfileState.seq;
  ps5ProfileState.busy = true;
  ps5ProfileState.error = '';
  buttonBusy('ps5-np-fetch', true, '下载中…');
  try {
    const res = await api('/api/ps5/profile/np/fetch', {}, 45000);
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq) return;
    if (ps5ProfileState.data && res.payload) ps5ProfileState.data.payload = res.payload;
    toast('已下载并保存 np-fake-signin-ps5.elf。', 'success');
  } catch (error) {
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    ps5ProfileState.error = error.message || '下载载荷失败。';
    toast(ps5ProfileState.error, 'error');
  } finally {
    if (reqEpoch === epoch && seq === ps5ProfileState.seq) {
      ps5ProfileState.busy = false;
      buttonBusy('ps5-np-fetch', false, '从 GitHub 下载');
      renderPs5AccountBody(ps5SelectedHost());
    }
  }
}

async function uploadNpSigninPayload(file) {
  if (!file || ps5ProfileState.busy) return;
  const reqEpoch = epoch;
  const seq = ++ps5ProfileState.seq;
  ps5ProfileState.busy = true;
  ps5ProfileState.error = '';
  buttonBusy('ps5-np-upload-btn', true, '上传中…');
  try {
    const res = await apiRaw(`/api/ps5/profile/np/upload?filename=${encodeURIComponent(file.name)}`, file);
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq) return;
    if (ps5ProfileState.data && res.payload) ps5ProfileState.data.payload = res.payload;
    toast(`已上传 ${file.name}。`, 'success');
  } catch (error) {
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    ps5ProfileState.error = error.message || '上传载荷失败。';
    toast(ps5ProfileState.error, 'error');
  } finally {
    if (reqEpoch === epoch && seq === ps5ProfileState.seq) {
      ps5ProfileState.busy = false;
      buttonBusy('ps5-np-upload-btn', false, '上传本地 .elf');
      if ($('ps5-np-upload-input')) $('ps5-np-upload-input').value = '';
      renderPs5AccountBody(ps5SelectedHost());
    }
  }
}

async function runPs5FakeSignIn() {
  const host = ps5SelectedHost();
  const data = ps5ProfileState.data;
  if (!host || !data || !data.target || ps5ProfileState.busy) return;
  const warn = data.slot_warning ? `\n\n注意：${data.slot_warning}` : '';
  if (!window.confirm(`确认对 ${data.target.username}（槽位 #${data.target.slot}）执行假登录 PSN？\n系统会先在主机上备份原始注册表与 auth.dat / config.dat，再发送 np-fake-signin-ps5.elf。完成后需要重启 PS5 使假登录生效。${warn}`)) {
    return;
  }
  const reqEpoch = epoch;
  const seq = ++ps5ProfileState.seq;
  const targetIp = host.ip;
  ps5ProfileState.busy = true;
  ps5ProfileState.error = '';
  ps5ProfileState.notice = '';
  buttonBusy('ps5-np-signin', true, '备份并假登录中…');
  try {
    const region = $('ps5-np-region') ? $('ps5-np-region').value.trim() : '';
    const res = await api('/api/ps5/profile/np/signin', {
      ip: targetIp,
      slot: data.target.slot,
      uid: data.target.uid,
      region
    }, 45000);
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq || ps5SelectedIp !== targetIp) return;
    if (res.profile) ps5ProfileState.data = res.profile;
    ps5ProfileState.notice = res.note || '已发送假登录载荷，请重启 PS5。';
    toast(res.verified ? '假登录写入并验证成功！请重启 PS5。' : '已发送假登录载荷，请查看主机提示。', res.verified ? 'success' : 'warning');
  } catch (error) {
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    ps5ProfileState.error = error.message || '假登录执行失败。';
    toast(ps5ProfileState.error, 'error');
  } finally {
    if (reqEpoch === epoch && seq === ps5ProfileState.seq) {
      ps5ProfileState.busy = false;
      buttonBusy('ps5-np-signin', false, '备份并执行假登录 PSN');
      renderPs5AccountBody(ps5SelectedHost());
    }
  }
}

async function undoPs5FakeSignIn() {
  const host = ps5SelectedHost();
  const data = ps5ProfileState.data;
  if (!host || !data || !data.target || ps5ProfileState.busy) return;
  if (!window.confirm(`确认撤销 ${data.target.username} 的假登录，恢复假登录前的注册表设置与 auth.dat / config.dat？恢复后需要重启 PS5。`)) {
    return;
  }
  const reqEpoch = epoch;
  const seq = ++ps5ProfileState.seq;
  const targetIp = host.ip;
  ps5ProfileState.busy = true;
  ps5ProfileState.error = '';
  ps5ProfileState.notice = '';
  buttonBusy('ps5-np-undo', true, '恢复中…');
  try {
    const res = await api('/api/ps5/profile/np/restore', { ip: targetIp, uid: data.target.uid }, 30000);
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq || ps5SelectedIp !== targetIp) return;
    if (res.profile) ps5ProfileState.data = res.profile;
    ps5ProfileState.notice = res.note || '已恢复原始设置，请重启 PS5。';
    toast('已撤销假登录，请重启 PS5。', 'success');
  } catch (error) {
    if (reqEpoch !== epoch || seq !== ps5ProfileState.seq) return;
    if (error.status === 401) { showLogin(error.message); return; }
    ps5ProfileState.error = error.message || '撤销假登录失败。';
    toast(ps5ProfileState.error, 'error');
  } finally {
    if (reqEpoch === epoch && seq === ps5ProfileState.seq) {
      ps5ProfileState.busy = false;
      buttonBusy('ps5-np-undo', false, '撤销假登录');
      renderPs5AccountBody(ps5SelectedHost());
    }
  }
}

function bindPs5ProfileEvents() {
  if (!$('ps5-panel-account')) return;
  $('ps5-account-refresh').addEventListener('click', () => loadPs5Profile(ps5SelectedIp));
  $('ps5-np-fetch').addEventListener('click', fetchNpSigninPayload);
  $('ps5-np-upload-btn').addEventListener('click', () => $('ps5-np-upload-input').click());
  $('ps5-np-upload-input').addEventListener('change', (event) => {
    const file = event.target.files && event.target.files[0];
    if (file) uploadNpSigninPayload(file);
  });
  $('ps5-np-signin').addEventListener('click', runPs5FakeSignIn);
  $('ps5-np-undo').addEventListener('click', undoPs5FakeSignIn);
  const regionSelect = $('ps5-np-region');
  if (regionSelect) {
    regionSelect.addEventListener('change', () => {
      regionSelect.dataset.userPicked = '1';
    });
  }
  const goAccount = $('ps5-pair-go-account');
  if (goAccount) {
    goAccount.addEventListener('click', () => {
      if ($('ps5-pair-dialog').open) $('ps5-pair-dialog').close();
      if (ps5PairIp) selectPs5Host(ps5PairIp);
      setPs5Tab('account');
    });
  }
}
