'use strict';

// Run the existing browser module in a small DOM fixture. Network startup is
// omitted so these tests exercise filtering and rendering without a service.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

class Element {
  constructor(tag = 'div') {
    this.tagName = tag;
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.style = {};
    this.value = '';
    this.textContent = '';
    this.hidden = false;
    this.disabled = false;
  }
  append(...nodes) { this.children.push(...nodes.flatMap((node) => node.tagName === 'fragment' ? node.children : [node])); }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  insertBefore(node, ref) {
    const existing = this.children.indexOf(node);
    if (existing >= 0) this.children.splice(existing, 1);
    const at = ref ? this.children.indexOf(ref) : -1;
    if (at >= 0) this.children.splice(at, 0, node);
    else this.children.push(node);
    return node;
  }
  remove() {}
  get childNodes() { return [...this.children]; }
  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(type, listener) {
    if (!this.listeners) this.listeners = new Map();
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(listener);
  }
  dispatch(type) { for (const listener of this.listeners?.get(type) || []) listener({ target: this }); }
  focus() {}
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatch('close'); }
  reset() {}
  get lastChild() { return this.children[this.children.length - 1] || null; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  get classList() {
    const owner = this;
    return { add(name) { owner.className = `${owner.className || ''} ${name}`.trim(); }, remove() {}, toggle() {}, contains: () => false };
  }
}

function fixture(extra = {}) {
  const nodes = new Map();
  const labels = [];
  const document = {
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, new Element());
      return nodes.get(id);
    },
    // Only the title-name labels are looked up by selector in these tests.
    querySelector(selector) { return extra.querySelector ? extra.querySelector(selector) : null; },
    querySelectorAll(selector) { return selector.startsWith('.title-name') ? labels : []; },
    createElement: (tag) => new Element(tag),
    createElementNS: (_, tag) => new Element(tag),
    createTextNode: (text) => ({ tagName: '#text', textContent: String(text), children: [] }),
    createDocumentFragment: () => new Element('fragment'),
    body: new Element('body')
  };
  // index.html loads classic scripts in order; joined they share one scope, as in the browser.
  // UI_WEB_DIR runs the same tests against a release package's bundled web/ (see release.yml).
  const webDir = process.env.UI_WEB_DIR || path.join(__dirname, '../web');
  const html = fs.readFileSync(path.join(webDir, 'index.html'), 'utf8');
  const scripts = [...html.matchAll(/<script src="\/([a-z0-9._-]+\.js)" defer><\/script>/g)].map((match) => match[1]);
  assert.equal(scripts[scripts.length - 1], 'app.js', 'app.js (event binding and startup) must load last');
  const source = '(() => {\n' + scripts.map((name) => fs.readFileSync(path.join(webDir, name), 'utf8')).join('\n');
  const startup = source.lastIndexOf('\nbindEvents();');
  assert.ok(startup > 0, 'browser module startup must be identifiable');
  const exposed = `${source.slice(0, startup)}
    globalThis.subject = { activity, repo, activitySelected, activityVisibleEvents,
      normalizeActivity, applyActivity, activityRow, activityAllowTarget, isAllowableDomain, formatAllowToast, renderBuiltinDomains,
      allowOneActivity, getActivityBusy: () => activityBusy,
      closeDialogNow, dialogsOpen,
      renderOverviewServices, renderOverviewTelemetry, hasActiveConsoleTransfer, maybeRefreshOverviewExtras,
      readOverviewRefreshRate, setOverviewRefreshRate, getOverviewRefreshMs: () => overviewRefreshMs,
      setActivityFilter, renderRepo, renderPs5Catalog,
      addPs5Host, getPs5Busy: () => ps5Busy,
      files, filesRow, renderFiles, nasRow, filesVisibleEntries, titleIdOf, titleNames, flushTitleNames, normalizeFilesEntries,
      filesVolumeLabel, filesVolumeIcon, renderFilesVolumes, NAS_PACKAGE,
      queueFilesUpload, enqueueFilesUploads,
      nas, nasArchiveSelection, nasArchiveSelections, nasInstallSelection, nasInstall, openNasInstallDialog,
      moveNasInstallItem, removeNasInstallItem, updateNasControls, mergeNasJobs,
      extractTask, packageTask, filesTransferTasks, filesTransferCard, renderFilesTransfers, clearFilesTransfers,
      isFilesJobCoveredByNas, isRemoteTransferCovered, normalizeFilesTransfers, normalizeFilesJob, normalizePs5,
      setNasJobs(value) { nasJobs = value; }, getNasJobs() { return nasJobs; },
      renderRestoreResult, backupFilename, renderSelfcheck, renderNotify, notifyState, normalizeNotify,
      renderQueryLogs, renderLogs, logs,
      library, normalizeLibrary, libraryCard, libraryVisible, renderLibrary, proxySummary, proxyModeLabel, proxyState, populateProxyForm, syncProxyFields, renderProxy, proxyValues, backupSources, backupTask,
      migrateTask, uninstallTask, libraryPackages, volumeKind, libraryScanNote, libraryCounts,
      cheatsState, renderCheatsConsole, renderCheatsRepos, renderCheatsNasBackups, renderCheatsNasControls,
      savesState, renderSavesConsole, renderSavesNasBackups, renderSavesJobs, savesVisibleList, savesFormatStamp,
      renderSavesAutoStatus, syncSavesAutoFields, refreshSavesJobs, stopSavesPolling,
      ps5ProfileState, renderPs5AccountBody, ps5ProfileReadinessText,
      populateNasSelect, nasParentPath,
      actHistory, renderStats, renderHistory, clearHistory, setActivityMode,
      updates, renderUpdates, loadVersion, refreshUpdates, checkUpdates, applyUpdate,
      scheduleUpdatePoll, stopUpdatePolling,
      hostUpdate, renderHostUpdate,
      normalizeRepo, renderUpstream, categoryChoices,
      inferUploadMetadata, autofillUploadMetadata, markUploadFieldEdited, bindUploadAutofill,
      resetUploadForm, openUploadDialog, closeUploadDialog,
      setCurrentSection(value) { currentSection = value; },
      advanceEpoch() { epoch += 1; },
      setAuthenticated(value) { authenticated = value; csrf = value ? 'test-csrf' : ''; } };
  })();`;
  const context = { document, console, location: { hostname: '192.168.1.2' }, setTimeout, clearTimeout, clearInterval,
    AbortController, ...extra };
  vm.runInNewContext(exposed, context);
  return { ...context.subject, labels, node: (id) => document.getElementById(id) };
}

const event = (target, extra = {}) => ({ target, selectable: true, domain: '', dst: '', client: '', port: null, name: '', category: '', kind: 'flow', verdict: 'blocked', ...extra });
const textOf = (node) => [node.textContent, ...node.children.map(textOf)].join(' ');

test('activity search combines status with trimmed, case-insensitive literal fields', () => {
  const ui = fixture();
  ui.activity.events = [
    event('domain:playstation.net', { domain: 'PlayStation.NET', client: '192.168.1.50', port: 443, name: 'Console', category: 'Gaming' }),
    event('domain:other.net', { domain: 'other.net', verdict: 'allowed', kind: 'dns' }),
    event('', { selectable: false, kind: 'service', name: '管理服务' })
  ];
  for (const query of [' playSTATION ', '192.168.1.50', '443', 'console', 'gaming', '网关']) {
    ui.node('activity-search').value = query;
    assert.equal(ui.activityVisibleEvents()[0].target, 'domain:playstation.net', query);
    assert.equal(ui.activityVisibleEvents().length, 1, query);
  }
  ui.node('activity-search').value = 'DNS';
  assert.equal(ui.activityVisibleEvents()[0].target, 'domain:other.net');
  ui.node('activity-search').value = '本机服务';
  assert.equal(ui.activityVisibleEvents()[0].kind, 'service');
  ui.node('activity-search').value = '.*';
  assert.equal(ui.activityVisibleEvents().length, 0, 'query must not be interpreted as regex');
  ui.node('activity-search').value = 'other';
  ui.setActivityFilter('blocked');
  assert.equal(ui.activityVisibleEvents().length, 0, 'status and query both apply');
});

test('filter changes remove hidden activity targets before batch actions', () => {
  const ui = fixture();
  ui.activity.loaded = true;
  ui.activity.events = [event('ip:1', { dst: '1' }), event('ip:2', { dst: '2', verdict: 'allowed' })];
  ui.activitySelected.add('ip:1');
  ui.activitySelected.add('ip:2');
  ui.setActivityFilter('blocked');
  assert.deepEqual([...ui.activitySelected], ['ip:1']);
  ui.node('activity-search').value = 'no match';
  ui.setActivityFilter('all');
  assert.equal(ui.activitySelected.size, 0);
});

test('repository search keeps raw totals and rerenders when only query changes', () => {
  const ui = fixture();
  Object.assign(ui.repo, { loaded: true, host: '192.168.1.2', items: [
    { name: 'Alpha', filename: 'alpha.elf', version: '1.0', category: 'Tools', author: 'Jane', description: 'Storage helper', size: 10 },
    { name: 'Beta', filename: 'beta.bin', version: '2.0', category: 'Games', author: 'Sam', description: 'Game helper', size: 20 }
  ], totalBytes: 30 });
  ui.node('repo-search').value = ' JANE ';
  ui.renderRepo();
  assert.equal(ui.node('repo-body').children.length, 1);
  assert.match(textOf(ui.node('repo-body')), /Alpha/);
  assert.match(ui.node('repo-summary').textContent, /共 2 个插件/);
  assert.match(ui.node('repo-search-summary').textContent, /1.*2/);
  ui.node('repo-search').value = 'missing';
  ui.renderRepo();
  assert.match(textOf(ui.node('repo-body')), /没有匹配/);
  ui.node('repo-search').value = '';
  ui.renderRepo();
  assert.equal(ui.node('repo-body').children.length, 2);
});

test('PS5 catalog searches description and distinguishes no match from empty', () => {
  const ui = fixture();
  ui.repo.loaded = true;
  ui.repo.items = [{ name: 'Alpha', filename: 'alpha.elf', version: '1.0', category: 'Tools', description: 'Storage helper', size: 10 }];
  const host = { ip: '192.168.1.50', installed: [], running: [], sourceAttached: true };
  ui.node('ps5-catalog-search').value = ' STORAGE ';
  ui.renderPs5Catalog(host);
  assert.match(textOf(ui.node('ps5-catalog-body')), /Alpha/);
  ui.node('ps5-catalog-search').value = 'missing';
  ui.renderPs5Catalog(host);
  assert.match(textOf(ui.node('ps5-catalog-body')), /没有匹配/);
  ui.repo.items = [];
  ui.renderPs5Catalog(host);
  assert.match(textOf(ui.node('ps5-catalog-body')), /插件目录为空/);
});

const findAll = (node, predicate) => [...(predicate(node) ? [node] : []), ...node.children.flatMap((child) => findAll(child, predicate))];

test('game title IDs in file and NAS names get a name label filled from one batch request', async () => {
  const requests = [];
  const fetch = async (url) => {
    requests.push(url);
    return {
      ok: true, status: 200,
      json: async () => ({
        titles: {
          PPSA21567: { name: '宇宙机器人', en: 'ASTRO BOT', zh: '宇宙机器人', source: 'builtin' },
          PPSA99000: { name: 'ProsperoStore', en: 'ProsperoStore', zh: '', source: 'console' }
        },
        pending: []
      })
    };
  };
  const ui = fixture({ fetch });
  ui.setAuthenticated(true);
  const folder = ui.filesRow({ name: 'PPSA99000', path: '/data/homebrew/PPSA99000', dir: true, size: 0, mtime: 0 });
  const image = ui.filesRow({ name: 'PPSA21567.ffpfsc', path: '/mnt/ext0/games/PPSA21567.ffpfsc', dir: false, size: 1, mtime: 0 });
  const plain = ui.filesRow({ name: 'README.md', path: '/data/homebrew/README.md', dir: false, size: 1, mtime: 0 });
  const unknown = ui.nasRow({ name: 'CUSA00000-app', path: '/games/CUSA00000-app', dir: true, size: 0, mtime: 0 });
  const nas = ui.nasRow({ name: 'ppsa21567.part01.rar', path: '/games/ppsa21567.part01.rar', dir: false, size: 1, mtime: 0 });
  const isLabel = (node) => node.className === 'title-name';
  const labels = [folder, image, plain, unknown, nas].map((row) => findAll(row, isLabel));
  assert.deepEqual(labels.map((found) => found.length), [1, 1, 0, 1, 1], 'only title-ID names get a label');
  ui.labels.push(...labels.flat());
  // The original file name is untouched.
  assert.match(textOf(image), /PPSA21567\.ffpfsc/);
  await ui.flushTitleNames();
  assert.equal(requests.length, 1, 'all rows share one request');
  const url = new URL(requests[0], 'https://x');
  assert.deepEqual(url.searchParams.get('ids').split(',').sort(), ['CUSA00000', 'PPSA21567', 'PPSA99000']);
  assert.deepEqual(url.searchParams.getAll('folder'), ['/data/homebrew/PPSA99000'], 'only PS5 folders ask for param.json');
  const [folderLabel, imageLabel, , unknownLabel, nasLabel] = labels.map((found) => found[0]);
  assert.equal(folderLabel.textContent, 'ProsperoStore');
  assert.equal(imageLabel.textContent, '宇宙机器人');
  assert.equal(imageLabel.attributes.title, '宇宙机器人\nASTRO BOT');
  assert.equal(nasLabel.textContent, '宇宙机器人');
  assert.equal(unknownLabel.hidden, true, 'unknown IDs keep only the file name');
  assert.equal(unknownLabel.textContent, '');
  // Cached afterwards (including misses): re-rendering issues no new request.
  ui.filesRow({ name: 'PPSA21567.ffpfsc', path: '/x/PPSA21567.ffpfsc', dir: false, size: 1, mtime: 0 });
  ui.nasRow({ name: 'CUSA00000-app', path: '/games/CUSA00000-app', dir: true, size: 0, mtime: 0 });
  assert.equal(ui.titleNames.queued.size, 0);
  // The file filter also matches the game name.
  ui.files.entries = [{ name: 'PPSA21567.ffpfsc', dir: false }, { name: 'README.md', dir: false }];
  ui.files.filter = '宇宙';
  assert.deepEqual(ui.filesVisibleEntries().map((entry) => entry.name), ['PPSA21567.ffpfsc']);
});

test('failed title lookups leave file names alone and are retried later', async () => {
  const fetch = async () => ({ ok: false, status: 500, json: async () => ({ error: 'boom' }) });
  const ui = fixture({ fetch });
  ui.setAuthenticated(true);
  const row = ui.filesRow({ name: 'PPSA03671', path: '/mnt/ext0/games/PPSA03671', dir: true, size: 0, mtime: 0 });
  await ui.flushTitleNames();
  assert.equal(ui.titleNames.cache.has('PPSA03671'), false);
  assert.equal(ui.titleNames.sentFolders.has('/mnt/ext0/games/PPSA03671'), false);
  assert.match(textOf(row), /PPSA03671/);
  assert.equal(ui.titleIdOf('UP9000-PPSA03671_00-MARVELSWOLVERINE'), 'PPSA03671');
  assert.equal(ui.titleIdOf('XPPSA03671'), null);
});

test('extract install is offered for one RAR volume and its job reads as an install', () => {
  const ui = fixture();
  ui.nas.entries = [
    { name: 'PPSA03671-app.part02.rar', path: '/dl/PPSA03671-app.part02.rar', dir: false },
    { name: 'notes.txt', path: '/dl/notes.txt', dir: false },
    { name: 'PPSA03671-app', path: '/dl/PPSA03671-app', dir: true }
  ];
  ui.nas.selected.add('/dl/PPSA03671-app.part02.rar');
  assert.equal(ui.nasArchiveSelection().name, 'PPSA03671-app.part02.rar');
  ui.nas.selected.add('/dl/notes.txt');
  assert.equal(ui.nasArchiveSelection(), null, 'only a single archive selection');
  ui.nas.selected.clear();
  ui.nas.selected.add('/dl/PPSA03671-app');
  assert.equal(ui.nasArchiveSelection(), null, 'folders are not archives');
  ui.nas.entries.push({ name: '._PPSA03671-app.part02.rar', path: '/dl/._PPSA03671-app.part02.rar', dir: false });
  ui.nas.selected.clear();
  ui.nas.selected.add('/dl/._PPSA03671-app.part02.rar');
  assert.equal(ui.nasArchiveSelection(), null, 'macOS ._ metadata files are not archives');

  const base = { id: 'j1', kind: 'extract', name: 'PPSA03671-app（7 个分卷）', source: 'NAS', dest: '/mnt/ext0/games',
    mode: 'install', bytes_done: 5, bytes_total: 10, files_done: 3, current: 'PPSA03671-app/eboot.bin', speed: 1, elapsed: 2, eta: 5 };
  const running = ui.extractTask({ ...base, state: 'running' });
  assert.equal(running.kind, 'extract');
  assert.equal(running.sub, 'NAS → /mnt/ext0/games');
  assert.match(running.line, /已解出 3 个文件 · 当前 PPSA03671-app\/eboot.bin/);
  assert.equal(typeof running.cancel, 'function');
  const done = ui.extractTask({ ...base, state: 'done', result_path: '/mnt/ext0/games/PPSA03671', note: '目标已存在同名文件夹' });
  assert.equal(done.sub, '已安装到 /mnt/ext0/games/PPSA03671');
  assert.match(done.line, /目标已存在同名文件夹/);
  assert.equal(done.cancel, null);
  assert.match(ui.extractTask({ ...base, state: 'queued', mode: 'merge' }).sub, /（合并）/);
  assert.match(ui.extractTask({ ...base, state: 'running', files_total: 308 }).line, /已解出 3 \/ 308 个文件/);
});

function uploadFixture() {
  const ui = fixture();
  ui.setAuthenticated(true);
  ui.node('repo-upload-form').reset = () => {
    for (const field of ['name', 'version', 'category', 'author', 'description']) ui.node(`repo-upload-${field}`).value = '';
    ui.node('repo-upload-file').files = [];
  };
  ui.bindUploadAutofill();
  return ui;
}
function chooseUpload(ui, filename) {
  ui.node('repo-upload-file').files = filename ? [{ name: filename }] : [];
  ui.node('repo-upload-file').dispatch('change');
}
function editUpload(ui, field, value) {
  ui.node(`repo-upload-${field}`).value = value;
  ui.node(`repo-upload-${field}`).dispatch('input');
}

test('upload filenames infer names and real versions without removing software prefixes', () => {
  const ui = uploadFixture();
  for (const [filename, name, version] of [
    ['zftpd-ps5-v1.7.0.elf', 'zftpd', 'v1.7.0'],
    ['etaHEN_2.5B.bin', 'etaHEN', '2.5B'],
    ['ps5upload-12.4.2.elf', 'ps5upload', '12.4.2'],
    ['zftpd-v1.7.0-ps5.ELF', 'zftpd', 'v1.7.0'],
    ['zftpd_ps5_v1.7.0.bin', 'zftpd', 'v1.7.0'],
    ['payload-v2.1.0-rc.1.elf', 'payload', 'v2.1.0-rc.1'],
    ['ps5upload.elf', 'ps5upload', ''],
    ['custom-tool-ps5.bin', 'custom-tool-ps5', ''],
    ['payload-2024.elf', 'payload-2024', '']
  ]) {
    const metadata = ui.inferUploadMetadata(filename);
    assert.equal(metadata.name, name, filename);
    assert.equal(metadata.version, version, filename);
    for (const field of ['author', 'category', 'description']) assert.equal(metadata[field], '', 'unknown metadata stays empty');
  }
});

test('selecting another upload replaces only automatically filled values and clears stale version', () => {
  const ui = uploadFixture();
  chooseUpload(ui, 'zftpd-ps5-v1.7.0.elf');
  assert.equal(ui.node('repo-upload-name').value, 'zftpd');
  assert.equal(ui.node('repo-upload-version').value, 'v1.7.0');
  chooseUpload(ui, 'etaHEN_2.5B.bin');
  assert.equal(ui.node('repo-upload-name').value, 'etaHEN');
  assert.equal(ui.node('repo-upload-version').value, '2.5B');
  chooseUpload(ui, 'ps5upload.elf');
  assert.equal(ui.node('repo-upload-name').value, 'ps5upload');
  assert.equal(ui.node('repo-upload-version').value, '');
});

test('upload filename inference preserves manual edits including intentionally emptied fields', () => {
  const ui = uploadFixture();
  chooseUpload(ui, 'zftpd-ps5-v1.7.0.elf');
  editUpload(ui, 'name', '我的文件服务');
  editUpload(ui, 'version', '');
  editUpload(ui, 'author', 'Maintainer');
  chooseUpload(ui, 'etaHEN_2.5B.bin');
  assert.equal(ui.node('repo-upload-name').value, '我的文件服务');
  assert.equal(ui.node('repo-upload-version').value, '');
  assert.equal(ui.node('repo-upload-author').value, 'Maintainer');
  const fresh = uploadFixture();
  fresh.node('repo-upload-name').value = '预先填写的名称';
  chooseUpload(fresh, 'ps5upload-12.4.2.elf');
  assert.equal(fresh.node('repo-upload-name').value, '预先填写的名称');
  assert.equal(fresh.node('repo-upload-version').value, '12.4.2');
});

test('upload metadata uses exact repository filename matches only and clears automatic rich metadata on switch', () => {
  const ui = uploadFixture();
  ui.repo.items = [{ filename: 'etaHEN_2.5B.bin', name: 'etaHEN 工具箱', version: '2.5 Beta',
    category: '系统工具', author: 'Official author', description: '已有仓库描述' }];
  chooseUpload(ui, 'etaHEN_2.5B.bin');
  for (const [field, expected] of Object.entries({ name: 'etaHEN 工具箱', version: '2.5 Beta',
    category: '系统工具', author: 'Official author', description: '已有仓库描述' })) {
    assert.equal(ui.node(`repo-upload-${field}`).value, expected);
  }
  editUpload(ui, 'author', '我的作者信息');
  chooseUpload(ui, 'etaHEN_2.5C.bin');
  assert.equal(ui.node('repo-upload-name').value, 'etaHEN');
  assert.equal(ui.node('repo-upload-version').value, '2.5C');
  assert.equal(ui.node('repo-upload-category').value, '');
  assert.equal(ui.node('repo-upload-description').value, '');
  assert.equal(ui.node('repo-upload-author').value, '我的作者信息');
  chooseUpload(ui, 'ETAHEN_2.5B.bin');
  assert.equal(ui.node('repo-upload-name').value, 'ETAHEN', 'metadata matching is case-sensitive and exact');
  assert.equal(ui.node('repo-upload-category').value, '');
});

test('manual rich metadata and values restored to the automatic text retain ownership', () => {
  const ui = uploadFixture();
  chooseUpload(ui, 'etaHEN_2.5B.bin');
  editUpload(ui, 'name', 'etaHEN');
  editUpload(ui, 'category', '我的分类');
  editUpload(ui, 'description', '我的描述');
  ui.repo.items = [{ filename: 'zftpd-ps5-v1.7.0.elf', name: 'zftpd', category: '网络', description: '仓库描述' }];
  chooseUpload(ui, 'zftpd-ps5-v1.7.0.elf');
  assert.equal(ui.node('repo-upload-name').value, 'etaHEN', 'input marks manual ownership even if text matches old automatic value');
  assert.equal(ui.node('repo-upload-category').value, '我的分类');
  assert.equal(ui.node('repo-upload-description').value, '我的描述');
  assert.equal(ui.node('repo-upload-version').value, 'v1.7.0', 'untouched fields still update');
});

test('cancelled file selection and unsupported extensions leave upload fields intact', () => {
  const ui = uploadFixture();
  chooseUpload(ui, 'ps5upload-12.4.2.elf');
  chooseUpload(ui, null);
  assert.equal(ui.node('repo-upload-name').value, 'ps5upload');
  assert.equal(ui.node('repo-upload-version').value, '12.4.2');
  chooseUpload(ui, 'notes.txt');
  assert.equal(ui.node('repo-upload-name').value, 'ps5upload');
});

test('upload reset and close/reopen clear automatic and manual ownership', () => {
  const ui = uploadFixture();
  chooseUpload(ui, 'etaHEN_2.5B.bin');
  editUpload(ui, 'name', 'Custom');
  ui.resetUploadForm();
  chooseUpload(ui, 'ps5upload-12.4.2.elf');
  assert.equal(ui.node('repo-upload-name').value, 'ps5upload');
  editUpload(ui, 'name', 'Custom again');
  ui.closeUploadDialog();
  ui.openUploadDialog();
  chooseUpload(ui, 'zftpd-ps5-v1.7.0.elf');
  assert.equal(ui.node('repo-upload-name').value, 'zftpd');
  assert.equal(ui.node('repo-upload-version').value, 'v1.7.0');
});

test('replacement uploads retain existing blank-means-keep metadata semantics', () => {
  const ui = uploadFixture();
  ui.openUploadDialog({ filename: 'zftpd.elf', name: '我的文件服务', version: '1.0', author: 'Existing author' });
  chooseUpload(ui, 'zftpd-ps5-v1.7.0.elf');
  assert.equal(ui.node('repo-upload-name').value, '');
  assert.equal(ui.node('repo-upload-version').value, '');
  assert.equal(ui.node('repo-upload-author').value, '');
  assert.equal(ui.node('repo-upload-name').placeholder, '我的文件服务');
  editUpload(ui, 'version', 'v1.7.0');
  chooseUpload(ui, 'other-v2.0.0.elf');
  assert.equal(ui.node('repo-upload-version').value, 'v1.7.0');
});

test('repository upstream status marks updatable plugins and keeps history for rollback', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  const sum = (c) => c.repeat(64);
  const data = ui.normalizeRepo({
    catalog: { items: [
      { filename: 'ftpsrv_v0.21.elf', name: 'FTP', version: 'v0.21', checksum: sum('a'),
        history: [{ filename: 'ftpsrv_v0.20.elf', version: 'v0.20', checksum: sum('b'), size: 10 }, { checksum: 'bad' }] },
      { filename: 'zftpd_v1.8.0.elf', name: 'zftpd', version: 'v1.8.0' },
      { filename: 'mine.elf', name: 'Mine' }
    ] },
    upstream: { checked_at: '2026-11-11T10:00:00', available: 1, items: {
      'ftpsrv_v0.21.elf': { state: 'available', version: 'v0.22', filename: 'ftpsrv_v0.22.elf' },
      'zftpd_v1.8.0.elf': { state: 'local_newer', version: 'v1.7.0' },
      'mine.elf': { state: 'duplicate', version: 'v0.22', filename: 'ftpsrv_v0.22.elf', owner: 'FTP', owner_filename: 'ftpsrv_v0.22.elf' } } }
  });
  assert.equal(data.upstream.items['mine.elf'].ownerFilename, 'ftpsrv_v0.22.elf', 'duplicate keeps the owning entry');
  assert.equal(data.items[0].history.map((record) => record.version).join(), 'v0.20', 'malformed records dropped');
  assert.equal(data.items[2].history.length, 0);
  Object.assign(ui.repo, data);
  ui.renderRepo();
  assert.match(ui.node('repo-upstream-line').textContent, /1 个插件有新版本/);
  assert.match(textOf(ui.node('repo-body')), /重复 · 最新版在「FTP」/);
  assert.equal(ui.node('repo-upstream-all').hidden, true, 'batch button only for two or more');
  ui.repo.upstream = null;
  ui.renderUpstream();
  assert.match(ui.node('repo-upstream-line').textContent, /尚未检查/);
});

test('upload category offers used categories first, defaults after, and creating a new one', () => {
  const ui = fixture();
  ui.repo.items = [
    { filename: 'a.elf', category: 'Files' }, { filename: 'b.elf', category: '工具' },
    { filename: 'c.elf', category: '工具' }, { filename: 'd.elf', category: 'Uncategorized' },
    { filename: 'ps5-payload-repository', category: '说明' }
  ];
  const all = ui.categoryChoices('');
  assert.deepEqual([...all.options], ['工具', 'Files', 'Loader', 'Kernel', 'System', 'Networking', 'Diagnostics']);
  assert.equal(all.create, '', 'nothing typed, nothing to create');
  assert.deepEqual([...ui.categoryChoices('net').options], ['Networking']);
  assert.equal(ui.categoryChoices('net').create, 'net', 'a partial match can still become a new category');
  assert.equal(ui.categoryChoices(' files ').create, '', 'an existing category in another case is not created twice');
  assert.equal(ui.categoryChoices('uncategorized').create, '', 'the server default is not offered as a category');
  assert.equal(ui.categoryChoices('模拟器').create, '模拟器');
});

const updateStatus = (overrides = {}) => ({
  current: '1.4.0', latest: null, available: false, checked_at: null,
  release_url: 'https://github.com/wujiezero/ps5-manage/releases', notes: '',
  check_error: '', supported: true, unsupported_reason: '', job: null, ...overrides
});
const jsonResponse = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
function updateFixture(fetch) {
  const timers = new Map();
  let sequence = 0;
  const ui = fixture({ fetch, setTimeout(callback, delay) { const id = ++sequence; timers.set(id, { callback, delay }); return id; },
    clearTimeout(id) { timers.delete(id); } });
  ui.setAuthenticated(true);
  return { ...ui, timers };
}

test('public version appears in settings and sidebar before release checks', async () => {
  const requests = [];
  const ui = updateFixture(async (url) => { requests.push(url); return jsonResponse({ version: '1.4.0', repository: 'wujiezero/ps5-manage' }); });
  await ui.loadVersion();
  assert.equal(ui.node('update-current').textContent, 'v1.4.0');
  assert.equal(ui.node('sidebar-version').textContent, 'v1.4.0');
  assert.equal(ui.node('update-latest').textContent, '未检查');
  assert.deepEqual(requests, ['/api/version']);
  assert.equal(ui.timers.size, 0, 'version lookup never starts update checks or polling');
});

test('update latest status distinguishes unchecked, no release, latest and available', () => {
  const ui = updateFixture();
  for (const [data, expected] of [
    [updateStatus(), '未检查'],
    [updateStatus({ checked_at: '2026-11-10T12:00:00Z' }), '暂无发布'],
    [updateStatus({ latest: '1.4.0', checked_at: '2026-11-10T12:00:00Z' }), 'v1.4.0 · 已是最新'],
    [updateStatus({ latest: '1.5.0', available: true }), '有更新 · v1.5.0']
  ]) {
    ui.updates.data = data;
    ui.renderUpdates();
    assert.equal(ui.node('update-latest').textContent, expected);
    assert.equal(ui.node('update-current').textContent, 'v1.4.0');
  }
});

test('settings shows whether internet fetches use a proxy', () => {
  const ui = updateFixture();
  for (const [proxy, expected] of [
    [undefined, '未知'],
    [{ configured: false, url: '', variable: '', error: '' }, '直连（未设置代理环境变量）'],
    [{ configured: true, url: 'http://192.0.2.50:6152', variable: 'https_proxy', error: '' },
      'HTTP 代理 http://192.0.2.50:6152 · 来自环境变量 https_proxy'],
    [{ configured: false, url: '', variable: 'https_proxy',
       error: 'https_proxy 不是可用的 HTTP 代理（只支持 http:// 或 https://，不支持 SOCKS）' }, /不支持 SOCKS/]
  ]) {
    ui.updates.data = updateStatus({ proxy });
    ui.renderUpdates();
    const cell = ui.node('update-proxy');
    if (expected instanceof RegExp) assert.match(cell.textContent, expected);
    else assert.equal(cell.textContent, expected);
  }
});

test('the last release check is a date, not 1970', () => {
  const ui = updateFixture();
  // The API sends Unix seconds; Date would read that number as milliseconds.
  ui.updates.data = updateStatus({ checked_at: 1794369653.6677148 });
  ui.renderUpdates();
  const shown = ui.node('update-checked').textContent;
  assert.doesNotMatch(shown, /^01\/22/, shown);
  assert.doesNotMatch(shown, /^1794/, shown);
  assert.match(shown, /^11\/1[01] /, shown);
});

test('update notes are text and unsupported installs still allow explicit checks', () => {
  const ui = updateFixture();
  ui.updates.data = updateStatus({ latest: '1.5.0', available: true, notes: '<img src=x onerror=alert(1)>',
    supported: false, unsupported_reason: '当前安装方式不支持在线更新', release_url: 'javascript:alert(1)' });
  ui.renderUpdates();
  assert.equal(ui.node('update-notes').textContent, '<img src=x onerror=alert(1)>');
  assert.equal(ui.node('update-notes').children.length, 0);
  assert.equal(ui.node('update-check').disabled, false);
  assert.equal(ui.node('update-apply').disabled, true);
  assert.match(ui.node('update-unsupported').textContent, /不支持在线更新/);
  assert.equal(ui.node('update-release').hidden, true, 'unsafe release links are never shown');
});

test('every active update phase disables actions and terminal failures stop polling', () => {
  const ui = updateFixture();
  for (const state of ['queued', 'downloading', 'validating', 'backing_up', 'installing', 'restarting', 'verifying']) {
    ui.updates.data = updateStatus({ latest: '1.5.0', available: true, job: { id: 'j1', state, version: '1.5.0' } });
    ui.renderUpdates();
    assert.equal(ui.node('update-check').disabled, true, state);
    assert.equal(ui.node('update-apply').disabled, true, state);
    assert.equal(ui.node('update-stepper').hidden, false, state);
    assert.equal(ui.node('update-progress').hidden, true, `${state}: the stepper replaces the text banner`);
  }
  ui.updates.data.job = { id: 'j1', state: 'downloading', version: '1.5.0', error: '临时网络错误，正在重试' };
  ui.renderUpdates();
  assert.equal(ui.node('update-progress').hidden, false, 'errors still show the text banner');
  for (const [state, text] of [['failed', /更新失败/], ['rolled_back', /已回滚/], ['done', /更新完成/]]) {
    ui.updates.data.job = { id: 'j1', state, error: state === 'done' ? '' : '下载或验证失败' };
    ui.renderUpdates();
    ui.scheduleUpdatePoll();
    assert.match(ui.node('update-progress').textContent, text);
    if (state !== 'done') assert.match(ui.node('update-progress').textContent, /下载或验证失败/);
    assert.equal(ui.node('update-check').disabled, false);
    assert.equal(ui.timers.size, 0, state);
  }
});

test('explicit check reports download metadata errors without hiding current version', async () => {
  const requests = [];
  const ui = updateFixture(async (url, options) => {
    requests.push([url, options]);
    return jsonResponse(updateStatus({ check_error: '无法连接 GitHub', checked_at: '2026-11-10T12:00:00Z' }));
  });
  await ui.checkUpdates();
  assert.equal(requests[0][0], '/api/updates/check');
  assert.equal(requests[0][1].method, 'POST');
  assert.equal(requests[0][1].headers['X-CSRF-Token'], 'test-csrf');
  assert.equal(requests[0][1].body, '{}');
  assert.match(ui.node('update-error').textContent, /无法连接 GitHub/);
  assert.match(ui.node('update-latest').textContent, /检查失败/);
  assert.doesNotMatch(ui.node('update-latest').textContent, /暂无发布/);
  assert.equal(ui.node('update-state').dataset.tone, 'error');
  assert.equal(ui.node('update-current').textContent, 'v1.4.0');
  assert.equal(ui.timers.size, 0);
});

test('one click applies latest version once and polls only while a job is active', async () => {
  const requests = [];
  const ui = updateFixture(async (url, options) => {
    requests.push([url, options]);
    return jsonResponse(updateStatus({ latest: '1.5.0', available: true,
      job: { id: 'j1', state: requests.length === 1 ? 'queued' : 'done', version: '1.5.0' } }));
  });
  ui.updates.data = updateStatus({ latest: '1.5.0', available: true });
  await ui.applyUpdate();
  assert.equal(requests[0][0], '/api/updates/apply');
  assert.equal(requests[0][1].body, '{"version":"1.5.0"}');
  await ui.applyUpdate();
  assert.equal(requests.length, 1, 'busy update cannot be submitted twice');
  assert.equal([...ui.timers.values()][0].delay, 2000);
  await ui.refreshUpdates();
  assert.equal(requests[1][0], '/api/updates');
  assert.equal(ui.timers.size, 0, 'finished jobs have no update polling');
});

test('restart network errors show reconnect and stop after five minutes with manual recovery', async () => {
  const ui = updateFixture(async () => { throw new TypeError('offline'); });
  ui.updates.data = updateStatus({ job: { id: 'j1', state: 'restarting', version: '1.5.0' } });
  await ui.refreshUpdates();
  assert.match(ui.node('update-progress').textContent, /重新连接/);
  assert.equal([...ui.timers.values()][0].delay, 2000);
  ui.updates.deadline = Date.now() - 1;
  ui.scheduleUpdatePoll();
  assert.equal(ui.timers.size, 0);
  assert.match(ui.node('update-progress').textContent, /5 分钟/);
  assert.equal(ui.node('update-retry').hidden, false);
  assert.equal(ui.node('update-reload').hidden, false);
  assert.equal(ui.node('update-apply').disabled, true, 'unknown result must not permit another install');
});

test('uncertain apply response reconnects without submitting another update', async () => {
  const requests = [];
  const ui = updateFixture(async (url) => { requests.push(url); throw new TypeError('offline'); });
  ui.updates.data = updateStatus({ latest: '1.5.0', available: true });
  await ui.applyUpdate();
  assert.match(ui.node('update-progress').textContent, /重新连接/);
  assert.equal(ui.node('update-apply').disabled, true);
  assert.equal([...ui.timers.values()][0].delay, 2000);
  await ui.applyUpdate();
  assert.deepEqual(requests, ['/api/updates/apply']);
});

test('an unrelated configuration change cannot strand an in-flight update status request', async () => {
  let respond;
  const ui = updateFixture(() => new Promise((resolve) => { respond = resolve; }));
  const pending = ui.refreshUpdates();
  ui.advanceEpoch();
  respond(jsonResponse(updateStatus({ current: '1.5.0' })));
  await pending;
  assert.equal(ui.updates.loading, false);
  assert.equal(ui.node('update-current').textContent, 'v1.5.0');
});

test('an explicit apply rejection shows server error without pretending to reconnect', async () => {
  const ui = updateFixture(async () => jsonResponse({ error: '更新包下载失败，请重试' }, 502));
  ui.updates.data = updateStatus({ latest: '1.5.0', available: true });
  await ui.applyUpdate();
  assert.match(ui.node('update-error').textContent, /更新包下载失败/);
  assert.equal(ui.node('update-progress').hidden, true);
  assert.equal(ui.node('update-apply').disabled, false);
  assert.equal(ui.timers.size, 0);
});

test('failed rollback reports both install and recovery errors', () => {
  const ui = updateFixture();
  ui.updates.data = updateStatus({ job: { id: 'j1', state: 'failed', version: '1.5.0',
    error: '服务验证失败', rollback_error: '无法恢复备份，请手动恢复' } });
  ui.renderUpdates();
  assert.match(ui.node('update-progress').textContent, /服务验证失败/);
  assert.match(ui.node('update-progress').textContent, /回滚失败：无法恢复备份，请手动恢复/);
  assert.doesNotMatch(ui.node('update-progress').textContent, /已回滚/);
});

test('plain status reads do not trigger release checks or idle polling', async () => {
  const requests = [];
  const ui = updateFixture(async (url) => { requests.push(url); return jsonResponse(updateStatus()); });
  await ui.refreshUpdates();
  assert.deepEqual(requests, ['/api/updates']);
  assert.equal(ui.timers.size, 0);
});

test('expired update session returns to login and stops polling', async () => {
  const ui = updateFixture(async () => jsonResponse({ error: '登录已失效' }, 401));
  ui.updates.data = updateStatus({ job: { id: 'j1', state: 'downloading' } });
  await ui.refreshUpdates();
  assert.equal(ui.node('app-shell').hidden, true);
  assert.equal(ui.node('login-view').hidden, false);
  assert.match(ui.node('login-message').textContent, /登录已失效/);
  assert.equal(ui.timers.size, 0);
});

test('macOS ._ metadata files never show in the file list', () => {
  const ui = fixture();
  const listed = ui.normalizeFilesEntries({ path: '/data', entries: [
    { name: '._PPSA03671', kind: 'file', size: 4096 }, { name: 'PPSA03671', dir: true }, { name: '.hidden', size: 1 }
  ] }, '/data');
  assert.equal(JSON.stringify(listed.entries.map((entry) => entry.name)), JSON.stringify(['PPSA03671', '.hidden']));
});

test('builtin DNS rows mark 本机劫持 after the domain, not in the verdict cell', () => {
  const ui = fixture();
  const normalized = ui.normalizeActivity({ events: [
    { kind: 'dns', domain: 'manuals.playstation.net', verdict: 'allowed', local: true, port: 53 },
    { kind: 'dns', domain: 'ps5.playstation.net', verdict: 'allowed', port: 53 }
  ] });
  assert.equal(normalized.events[0].local, true);
  assert.equal(normalized.events[1].local, false);
  const localRow = ui.activityRow(normalized.events[0]);
  const otherRow = ui.activityRow(normalized.events[1]);
  const domainCell = (row) => row.children[3];
  const verdictCell = (row) => row.children[6];
  assert.match(textOf(domainCell(localRow)), /manuals\.playstation\.net 本机劫持/);
  assert.doesNotMatch(textOf(verdictCell(localRow)), /本机劫持/);
  assert.match(textOf(verdictCell(localRow)), /允许/);
  assert.doesNotMatch(textOf(otherRow), /本机劫持/);
});

test('builtin domain block lists server domains and hides when absent', () => {
  const ui = fixture();
  ui.renderBuiltinDomains(['manuals.playstation.net', 'ena.net.playstation.net'], '192.0.2.10');
  assert.equal(ui.node('builtin-domains').hidden, false);
  assert.equal(ui.node('builtin-domain-list').children.length, 2);
  assert.equal(ui.node('builtin-host-ip').textContent, '192.0.2.10');
  ui.renderBuiltinDomains([], '192.0.2.10');
  assert.equal(ui.node('builtin-domains').hidden, true);
});

test('interrupted NAS transfers show 已中断 and a retry button; extraction only a cleanup hint', () => {
  const ui = fixture();
  const base = { source: 'NAS', dest: '/data', bytes_done: 10, bytes_total: 100, speed: 0, elapsed: 3, eta: null,
    files_done: 0, files_total: 2, files_skipped: 0, files_failed: 0, errors: [] };
  ui.setNasJobs([
    { ...base, id: 'a', kind: 'nas', name: 'movies', state: 'failed', error: '服务重启时中断', interrupted: true },
    { ...base, id: 'b', kind: 'extract', name: 'Game.rar', state: 'failed', error: '服务重启时中断', interrupted: true,
      staging: '/data/games/.extract-b' },
    { ...base, id: 'c', kind: 'nas', name: 'running', state: 'running' }
  ]);
  const [nasTask, extract, running] = ui.filesTransferTasks();
  assert.equal(typeof nasTask.retry, 'function');
  assert.equal(extract.retry, undefined);
  assert.equal(running.retry, null);
  assert.match(extract.line, /\.extract-b/);
  const card = ui.filesTransferCard(nasTask);
  assert.match(textOf(card), /已中断/);
  assert.match(textOf(card), /重试/);
  assert.doesNotMatch(textOf(ui.filesTransferCard(running)), /重试/);
});

test('automatic retries and resumes are counted on the NAS task card', () => {
  const ui = fixture();
  const base = { source: 'NAS', dest: '/data', bytes_done: 10, bytes_total: 100, speed: 0, elapsed: 3, eta: null,
    files_done: 1, files_total: 2, files_skipped: 0, files_failed: 0, errors: [], kind: 'nas', state: 'running' };
  ui.setNasJobs([{ ...base, id: 'a', name: 'movies', retries: 2, resumed: 1 }, { ...base, id: 'b', name: 'old' }]);
  const [retried, older] = ui.filesTransferTasks();
  assert.match(textOf(ui.filesTransferCard(retried)), /自动重试 2 次.*续传 1 次/);
  assert.doesNotMatch(textOf(ui.filesTransferCard(older)), /重试|续传/, 'older servers omit the fields');
});

test('PKG and cheat ZIP rows get their own action; package jobs show steps and a retry', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  ui.files.info = { reachable: true, host: '192.0.2.5' };
  const find = (node, test) => (test(node) ? node : node.children.map((child) => find(child, test)).find(Boolean));
  const action = (entry) => find(ui.nasRow({ dir: false, size: 1, mtime: 0, ...entry }),
    (node) => node.tagName === 'button' && /nas-row-action/.test(node.className || ''));
  assert.equal(action({ name: 'CUSA12345.pkg', path: '/g/CUSA12345.pkg' }).textContent, '安装 PKG');
  assert.equal(action({ name: 'CUSA12345 金手指.zip', path: '/g/a.zip' }).textContent, '导入金手指');
  assert.equal(action({ name: 'Trainer v2.ZIP', path: '/g/b.zip' }).textContent, '导入金手指');
  assert.equal(action({ name: 'saves.zip', path: '/g/c.zip' }), undefined);
  assert.equal(action({ name: '._CUSA12345.pkg', path: '/g/._x.pkg' }), undefined);

  const base = { id: 'p', kind: 'package', name: 'CUSA12345.pkg', source: 'NAS', host: '192.0.2.5',
    bytes_done: 10, bytes_total: 100, speed: 0, elapsed: 3, eta: null, errors: [] };
  const running = ui.packageTask({ ...base, state: 'running', phase: 'install' });
  assert.equal(running.kind, 'package');
  assert.match(running.line, /准备 → 传输 → 【安装】 → 确认/);
  assert.equal(running.retry, null);
  const busy = ui.packageTask({ ...base, state: 'failed', error_code: 'busy', error: 'x' });
  assert.equal(typeof busy.retry, 'function');
  assert.match(busy.line, /tom-ps5-usbnet 正忙/);
  assert.match(ui.packageTask({ ...base, state: 'done_with_warnings', warning: '游戏可能无法启动' }).line, /可能无法启动/);
  ui.setNasJobs([{ ...base, state: 'queued', phase: 'prepare' }]);
  assert.match(textOf(ui.filesTransferCard(ui.filesTransferTasks()[0])), /CUSA12345\.pkg/);
});

test('extraction cards mention imported cheats and a failed cheat step', () => {
  const ui = fixture();
  const base = { id: 'e', kind: 'extract', name: 'Game.rar', source: 'NAS', dest: '/data', bytes_done: 1, bytes_total: 1,
    files_done: 1, errors: [], state: 'done' };
  assert.match(ui.extractTask({ ...base, cheat_result: { written: ['a', 'b'] } }).line, /已导入 2 个金手指文件.*重新加载/);
  assert.match(ui.extractTask({ ...base, state: 'done_with_warnings', cheat_error: '金手指导入失败：坏 ZIP' }).line, /坏 ZIP/);
});

test('game library cards: cover only for title IDs, register only for ID-named folders, size sorting', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  const data = ui.normalizeLibrary({ host: '192.0.2.5', games: [
    { title: 'CUSA12345', name: '某游戏', folder: 'CUSA12345', path: '/data/homebrew/CUSA12345', volume: '/data', volume_label: 'data', platform: 'PS4', size: null, kind: 'folder', scan_root: '/data/homebrew' },
    { title: 'PPSA01234', name: 'Big', folder: 'PPSA01234-app', path: '/mnt/ext0/games/PPSA01234-app', volume: '/mnt/ext0', platform: 'PS5', size: 5 << 30, scan_root: '/mnt/ext0/games' },
    { title: '', name: 'Homebrew<script>', folder: 'Homebrew', path: '/data/homebrew/Homebrew', volume: '/data', size: 1024, scan_root: '/data/homebrew' },
    { name: 'bad' }
  ], volumes: [{ path: '/data', label: 'data' }, { path: '/mnt/ext0', label: 'ext0' }],
  scan_paths: [{ path: '/data/homebrew', volume: '/data', exists: true, games: 2 }, { path: '/mnt/ext0/games', volume: '/mnt/ext0', exists: true, games: 1 }],
  scan_config: { source: 'config', file: '/data/shadowmount/config.ini', depth: 1, skipped: ['/mnt/smb/x'] } });
  assert.equal(data.games.length, 3);
  assert.equal(data.scanPaths.length, 2);
  const buttons = (card) => {
    const out = [];
    const walk = (node) => { if (node.tagName === 'button') out.push(node.textContent); node.children.forEach(walk); };
    walk(card);
    return out;
  };
  const [plain, big, homebrew] = data.games.map(ui.libraryCard);
  assert.deepEqual(buttons(plain), ['计算大小', '打开文件夹', '迁移', '注册图标', '卸载']);
  assert.ok(!buttons(big).includes('注册图标'), 'folder name differs from the title ID');
  assert.ok(buttons(big).includes('5.0 GB') || buttons(big).some((label) => /GB/.test(label)));
  assert.equal(homebrew.children[0].tagName, 'span', 'no cover request without a title ID');
  assert.equal(plain.children[0].tagName, 'img');
  assert.match(plain.children[0].src, /\/api\/library\/icon\?path=%2Fdata%2Fhomebrew%2FCUSA12345/);
  assert.match(textOf(homebrew), /Homebrew<script>/, 'names are text, never markup');
  Object.assign(ui.library, data, { loaded: true });
  ui.node('library-sort').value = 'size';
  assert.deepEqual(ui.libraryVisible().map((game) => game.name), ['Big', 'Homebrew<script>', '某游戏']);
  ui.node('library-sort').value = 'name';
  ui.node('library-search').value = 'cusa';
  assert.deepEqual(ui.libraryVisible().map((game) => game.title), ['CUSA12345']);
  ui.node('library-search').value = '';
  ui.node('library-volume').value = '/mnt/ext0/games';
  assert.deepEqual(ui.libraryVisible().map((game) => game.name), ['Big']);
  const note = ui.libraryScanNote();
  assert.match(note, /config\.ini/);
  assert.match(note, /\/data\/homebrew、\/mnt\/ext0\/games/);
  assert.match(note, /\/mnt\/smb\/x/);
  assert.equal(ui.libraryCounts(), '3 个游戏文件夹');
});

test('image games: listed with their format, no register button, registration from the ShadowMount+ mount', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  Object.assign(ui.library, ui.normalizeLibrary({ host: '192.0.2.5', games: [
    { title: 'PPSA01476', name: 'Rift Apart', folder: 'PPSA01476.ffpfsc', path: '/mnt/ext0/games/PPSA01476.ffpfsc', volume: '/mnt/ext0',
      platform: 'PS5', size: 37 << 30, kind: 'image', format: 'ffpfsc', scan_root: '/mnt/ext0/games' },
    { title: 'PPSA03671', name: 'Folder', folder: 'PPSA03671', path: '/mnt/ext0/games/PPSA03671', volume: '/mnt/ext0', kind: 'folder', scan_root: '/mnt/ext0/games' }
  ], volumes: [{ path: '/data' }, { path: '/mnt/ext0' }], scan_paths: [{ path: '/mnt/ext0/games', volume: '/mnt/ext0' }, { path: '/data/homebrew', volume: '/data' }] }), { loaded: true });
  ui.library.apps = { loaded: true, loading: false, available: true, error: '', titles: [
    { title: 'PPSA01476', name: 'Rift Apart', origin: 'registered', source: '/mnt/shadowmnt/PPSA01476_944c3c47', system: false, imageBacked: true }] };
  const image = ui.libraryCard(ui.library.games[0]);
  const labels = [];
  const walk = (node) => { if (node.tagName === 'button') labels.push(node.textContent); node.children.forEach(walk); };
  walk(image);
  assert.ok(!labels.includes('注册图标'), 'ShadowMount+ registers images itself');
  assert.ok(labels.includes('迁移'));
  assert.match(textOf(image), /镜像 FFPFSC/);
  assert.match(textOf(image), /已注册图标/);
  assert.doesNotMatch(textOf(ui.libraryCard(ui.library.games[1])), /已注册图标/, 'the folder copy is not the mounted image');
  assert.equal(ui.libraryCounts(), '1 个游戏文件夹、1 个镜像');
});

test('PKG installs join the library as uninstall-only cards; registered folders are marked', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  Object.assign(ui.library, ui.normalizeLibrary({ host: '192.0.2.5', games: [
    { title: 'PPSA01234', name: 'Folder', folder: 'PPSA01234', path: '/data/games/PPSA01234', volume: '/data', size: null }
  ], volumes: [{ path: '/data' }, { path: '/mnt/ext0' }] }), { loaded: true });
  ui.library.apps = { loaded: true, loading: false, available: true, error: '', titles: [
    { title: 'PPSA01234', name: 'Folder', origin: 'registered', source: '/data/games/PPSA01234', system: false },
    { title: 'PPSA05555', name: 'Pkg', origin: 'pkg', source: '', system: false },
    { title: 'NPXS40000', name: 'System', origin: 'system', source: '', system: true }] };
  assert.deepEqual(ui.libraryPackages().map((game) => game.title), ['PPSA05555']);
  ui.node('library-sort').value = 'name';
  ui.node('library-search').value = '';
  ui.node('library-volume').value = '';
  assert.deepEqual(ui.libraryVisible().map((game) => game.name), ['Folder', 'Pkg']);
  ui.node('library-volume').value = 'pkg';
  assert.deepEqual(ui.libraryVisible().map((game) => game.name), ['Pkg']);
  const buttons = (card) => {
    const out = [];
    const walk = (node) => { if (node.tagName === 'button') out.push(node.textContent); node.children.forEach(walk); };
    walk(card);
    return out;
  };
  assert.deepEqual(buttons(ui.libraryCard(ui.libraryPackages()[0])), ['卸载']);
  assert.match(textOf(ui.libraryCard(ui.library.games[0])), /已注册图标/);
  assert.equal(ui.volumeKind('/mnt/usb0', ''), 'USB 外接硬盘（/mnt/usb0）');
  assert.equal(ui.volumeKind('/data', '/data'), '内置存储（/data）');
});

test('migrate and uninstall task cards show their steps, results and retry', () => {
  const ui = fixture();
  const migrating = ui.migrateTask({ id: 'm1', kind: 'migrate', name: 'Demo', state: 'running', phase: 'verify', auto_register: true,
    paths: ['/data/games/X'], target: '/mnt/ext0/games/X', bytes_done: 5, bytes_total: 10 });
  assert.match(migrating.line, /复制 → 【校验】 → 放到位 → 注册图标/);
  assert.equal(migrating.sub, '/data/games/X → /mnt/ext0/games/X');
  const failed = ui.migrateTask({ id: 'm2', kind: 'migrate', name: 'Demo', state: 'failed', phase: 'copy', error: 'x', target: '/t' });
  assert.ok(failed.retry);
  assert.match(failed.line, /原文件夹没有改动/);
  const done = ui.migrateTask({ id: 'm3', kind: 'migrate', name: 'Demo', state: 'done_with_warnings', target: '/mnt/ext0/games/X',
    source_error: '原文件夹没删掉' });
  assert.match(done.line, /已迁移到 \/mnt\/ext0\/games\/X · 原文件夹没删掉/);
  const removing = ui.uninstallTask({ id: 'u1', kind: 'uninstall', name: 'Pkg', state: 'running', phase: 'icon', path: '', title: 'PPSA05555',
    delete_cheats: false, delete_saves: true });
  assert.equal(removing.line, '检查 → 【移除图标】 → 存档');
  assert.equal(removing.cancel, null, 'a running uninstall cannot be canceled half way');
  const removed = ui.uninstallTask({ id: 'u2', kind: 'uninstall', name: 'Folder', state: 'done', path: '/data/games/X', title: 'PPSA01234',
    steps: ['icon', 'files', 'cheats'], cheats_deleted: 2, warnings: [] });
  assert.equal(removed.line, '已移除主屏幕图标 · 已删除游戏文件夹 · 删除 2 个金手指文件');
  const card = ui.filesTransferCard(removed);
  assert.match(textOf(card), /游戏卸载/);
  assert.doesNotMatch(textOf(card), /预计剩余/, 'no byte statistics for an uninstall');
});

test('backup sources add read-only presets once; backup cards show target, skips and retry', () => {
  const ui = fixture();
  ui.nas.backupRoots = ['/user/av_contents', '/data/savedata'];
  const sources = ui.backupSources({ path: '/data/savedata', name: 'savedata', dir: true });
  assert.deepEqual(JSON.parse(JSON.stringify(sources.map((item) => [item.path, item.checked]))), [['/data/savedata', true], ['/user/av_contents', false]]);
  assert.match(sources[1].label, /只读/);
  const base = { id: 'b', kind: 'backup', name: 'savedata', source: 'PS5 192.0.2.5', nas_name: '家里 NAS',
    target: '/ps5/192.0.2.5/20261112-101010', dest: '/ps5', mode: 'snapshot', bytes_done: 1, bytes_total: 2,
    files_done: 1, files_total: 2, files_skipped: 0, files_failed: 0, errors: [] };
  const running = ui.backupTask({ ...base, state: 'running' });
  assert.equal(running.kind, 'backup');
  assert.match(running.sub, /家里 NAS \/ps5\/192\.0\.2\.5\/20261112-101010（快照）/);
  assert.equal(running.retry, null);
  assert.equal(typeof ui.backupTask({ ...base, state: 'failed', error: '2 个文件没有备份成功' }).retry, 'function');
  assert.match(ui.backupTask({ ...base, state: 'done', files_skipped: 3 }).line, /3 个文件.*跳过/);
  ui.setNasJobs([{ ...base, state: 'queued' }]);
  assert.equal(ui.filesTransferTasks()[0].kind, 'backup');
});

test('overview DNS preview has its own renderer and never writes into the run-log viewer', () => {
  const ui = fixture();
  assert.notEqual(ui.renderQueryLogs, ui.renderLogs);
  ui.renderQueryLogs([{ action: 'allowed', domain: 'a.example' }, { action: 'blocked', domain: 'b.example' }, { action: 'cached' }]);
  assert.equal(ui.node('query-total').textContent, '3');
  assert.equal(ui.node('logs-view').children.length, 0);
});

test('restore results are listed as text with their state; backup names are sanitized', () => {
  const ui = fixture();
  const items = ui.renderRestoreResult({ items: [
    { id: 'policy', title: '访问策略', state: 'restored', detail: '已应用' },
    { id: 'nas', title: 'NAS 连接', state: 'weird', detail: '<b>x</b>' }
  ] });
  assert.equal(items.length, 2);
  const list = ui.node('restore-result');
  assert.equal(list.hidden, false);
  assert.equal(list.children[0].textContent, '访问策略：已恢复 · 已应用');
  assert.equal(list.children[1].dataset.state, 'failed', 'unknown states show as failures');
  assert.match(list.children[1].textContent, /<b>x<\/b>/, 'server text stays text');
  assert.equal(ui.backupFilename('attachment; filename="ps5-manage-backup-1.tar.gz"', 'x'), 'ps5-manage-backup-1.tar.gz');
  assert.equal(ui.backupFilename('attachment; filename="../evil"', 'fallback.tar.gz'), 'fallback.tar.gz');
  ui.renderRestoreResult({});
  assert.equal(list.hidden, true);
});

test('self-check results show a badge, detail and a fix only for problems', () => {
  const ui = fixture();
  ui.renderSelfcheck({ time: '2026-11-12T10:00:00+08:00', results: [
    { id: 'dns', title: 'DNS 劫持', status: 'ok', detail: '3 个内置域名都解析到本机', fix: 'ignored' },
    { id: 'gateway', title: '网关', status: 'fail', detail: 'ps5guard 规则表不存在', fix: '查看运行日志' },
    { id: 'odd', title: '<i>x</i>', status: 'strange', detail: '', fix: '' }
  ] });
  const list = ui.node('selfcheck-list');
  assert.equal(list.hidden, false);
  assert.equal(list.children.length, 3);
  assert.equal(list.children[0].dataset.status, 'ok');
  assert.doesNotMatch(textOf(list.children[0]), /建议/);
  assert.match(textOf(list.children[1]), /异常.*网关.*ps5guard.*建议：查看运行日志/);
  assert.equal(list.children[2].dataset.status, 'fail', 'unknown status is shown as a failure');
  assert.match(textOf(list.children[2]), /<i>x<\/i>/);
  assert.match(ui.node('selfcheck-time').textContent, /1 项异常/);
  ui.renderSelfcheck(null);
  assert.equal(list.hidden, true);
});

test('notification channels list type, events and a missing secret, never a secret value', () => {
  const ui = fixture();
  Object.assign(ui.notifyState, ui.normalizeNotify({ channels: [
    { id: 'a', name: '手机', type: 'bark', enabled: true, events: ['transfer.finished', 'transfer.failed'], has_secret: true, secret_ok: true },
    { id: 'b', name: '', type: 'telegram', enabled: false, events: [], has_secret: false, secret_ok: true },
    { name: 'no id' }
  ], events: { 'transfer.finished': 'NAS 传输完成' } }));
  ui.renderNotify();
  const list = ui.node('notify-list');
  assert.equal(list.hidden, false);
  assert.equal(ui.node('notify-empty').hidden, true);
  assert.equal(list.children.length, 2, 'entries without an id are dropped');
  assert.match(textOf(list.children[0]), /手机.*Bark · 2 个事件/);
  assert.match(textOf(list.children[1]), /Telegram.*已停用.*需要重新填写密钥/);
  assert.match(textOf(list.children[0]), /测试.*编辑.*删除/);
  Object.assign(ui.notifyState, ui.normalizeNotify({ channels: [] }));
  ui.renderNotify();
  assert.equal(ui.node('notify-empty').hidden, false);
  assert.deepEqual(Object.keys(ui.notifyState.events), ['transfer.finished'], 'event labels are kept');
});

test('activity stats draw SVG bars by attribute and offer 放行 only for blocked targets not yet allowed', () => {
  const ui = fixture();
  ui.actHistory.stats = { days: 7, rows: 12, per_day: [{ day: '2026-11-11', allowed: 3, blocked: 1 }, { day: '2026-11-12', allowed: 0, blocked: 5 }],
    top_blocked: [{ target: 'domain:ads.example', hits: 5, clients: 1, last: 1, name: '', category: '广告', allowed_now: false },
      { target: 'ip:203.0.113.9', hits: 1, clients: 1, last: 1, allowed_now: true }],
    top_allowed: [{ target: 'domain:ok.example', hits: 3, clients: 2, last: 1 }], clients: [{ client: '192.0.2.142', allowed: 3, blocked: 6, last: 1800000000 }] };
  ui.renderStats();
  const chart = ui.node('stats-chart');
  const bars = chart.children.filter((node) => node.tagName === 'rect');
  assert.equal(bars.length, 4);
  assert.ok(bars.every((bar) => bar.attributes.height !== undefined && bar.attributes.style === undefined), 'sizes are attributes, never inline style');
  assert.equal(bars[3].attributes.class, 'bar-blocked');
  const blocked = ui.node('stats-top-blocked').children;
  assert.match(textOf(blocked[0]), /ads\.example.*5 次.*广告.*放行/);
  assert.doesNotMatch(textOf(blocked[1]), /放行$/);
  assert.match(textOf(blocked[1]), /已放行（现在）/);
  assert.doesNotMatch(textOf(ui.node('stats-top-allowed').children[0]), /放行$/);
  assert.match(ui.node('stats-summary').textContent, /共 9 条记录，其中未放行 6 条/);
  assert.equal(ui.node('stats-clients').children.length, 1);
});

test('activity history rows reuse the live row without checkboxes', () => {
  const ui = fixture();
  ui.actHistory.loaded = true;
  ui.actHistory.events = [{ id: 3, kind: 'dns', domain: 'ads.example', client: '192.0.2.142', verdict: 'blocked', time: '2026-11-12T10:00:00+08:00', target: 'domain:ads.example', allowed_now: false }];
  ui.actHistory.next = 3;
  ui.renderHistory();
  const body = ui.node('history-body');
  assert.equal(body.children.length, 1);
  assert.match(textOf(body.children[0]), /ads\.example.*未放行/);
  assert.equal(ui.node('history-more').hidden, false);
  assert.match(ui.node('history-summary').textContent, /已显示 1 条，还有更早的记录/);
});

test('hosts remembered from an earlier run are marked until the scan reaches them', () => {
  const ui = fixture();
  const { hosts } = ui.normalizePs5({ hosts: [
    { ip: '192.0.2.8', online: false, remembered: true, last_seen: 1800000000, name: 'Den', firmware: '9.60' },
    { ip: '192.0.2.9', online: true }
  ] });
  assert.equal(hosts[0].remembered, true);
  assert.equal(hosts[0].lastSeen, 1800000000 * 1000);
  assert.equal(hosts[0].rememberedName, 'Den');
  assert.equal(hosts[1].remembered, false, 'older servers omit the field');
});

test('activity rows render 10th action cell with one-click 放行 preferring domain', () => {
  const ui = fixture();
  ui.applyActivity(ui.normalizeActivity({ events: [
    { kind: 'flow', domain: 'api.example.com', dst: '203.0.113.5', port: 443, verdict: 'blocked', allowed_now: false },
    { kind: 'dns', domain: 'manuals.playstation.net', verdict: 'allowed', local: true, allowed_now: true },
    { kind: 'flow', domain: 'ok.example.com', dst: '203.0.113.8', port: 443, verdict: 'allowed', allowed_now: true }
  ] }));
  const rows = ui.node('activity-body').children;
  assert.equal(rows[0].children.length, 10);
  const btn = rows[0].children[9].children[0];
  assert.equal(btn.textContent, '放行');
  assert.equal(ui.activityAllowTarget(ui.activity.events[0]), 'domain:api.example.com');
  assert.equal(rows[1].children[9].children[0].textContent, '内置域名');
  assert.equal(rows[2].children[9].children[0].textContent, '已放行');
  assert.match(ui.formatAllowToast('b.example.com', { summary: { domains: { merged_wildcards: ['*.example.com'] } } }), /\*\.example\.com/);
});

test('overview service cards render web links in new tab and protocol cards as copy buttons', () => {
  const ui = fixture();
  ui.renderOverviewServices({
    host: '192.0.2.50', online: true, scanned_ports: 17,
    services: [
      { port: 8084, protocol: 'http', web: true, name: 'Payload Manager', description: 'Web panel', repo: 'itsPLK/ps5-payload-manager', url: 'http://192.0.2.50:8084/' },
      { port: 2120, protocol: 'ftp', web: false, name: 'FTP Server', description: 'zftpd', repo: 'zftpd', url: 'ftp://192.0.2.50:2120/' }
    ]
  });
  const grid = ui.node('overview-services-grid');
  assert.equal(grid.children.length, 2);
  assert.equal(grid.children[0].tagName, 'a');
  assert.equal(grid.children[0].target, '_blank');
  assert.equal(grid.children[0].rel, 'noopener noreferrer');
  assert.equal(grid.children[1].tagName, 'button');
  assert.match(textOf(grid.children[1]), /复制地址/);
});

test('overview telemetry cards render cpu, memory, storage thresholds and game fps', () => {
  const ui = fixture();
  ui.renderOverviewTelemetry({
    host: '192.0.2.50', engine_available: true, has_hw: true, firmware: '9.60',
    cpu: { freq_ghz: 3.2, cores: 16, temp_c: 78.0, soc_temp_c: 77.0, power_w: 214.2, load_pct: 16, fan_pct: 23 },
    memory: { used_bytes: 10.5 * 1073741824, total_bytes: 16 * 1073741824, direct_bytes: 12.3 * 1073741824, swap_bytes: 3.6 * 1048576, wired_bytes: 766 * 1048576, used_pct: 65.4 },
    volumes: [{ label: '扩展 M.2 存储', path: '/mnt/ext0', used_bytes: 915 * 1073741824, total_bytes: 954 * 1073741824, free_bytes: 39 * 1073741824, percent: 95.9 }],
    game: { running: true, title_id: 'PPSA26344', name: '羊蹄山之魂', title_en: 'Ghost of Yōtei', developer: 'Sucker Punch Productions', fps: 40 }
  });
  assert.equal(ui.node('telemetry-cpu-freq').textContent, '3.20 GHz');
  assert.match(textOf(ui.node('telemetry-mem-used-total')), /10\.5 GB.*16\.0 GB/);
  assert.equal(ui.node('telemetry-mem-note').textContent, 'tom-ps5-usbnet 读数');
  assert.equal(ui.node('telemetry-cpu-temp').textContent, '78.0°C');
  assert.equal(ui.node('telemetry-fps-val').textContent, '40');
  assert.equal(ui.node('telemetry-game-name').textContent, '羊蹄山之魂');
  assert.match(textOf(ui.node('overview-storage-list')), /95\.9%/);
});

test('non-standard single-label DNS names like file are non-selectable and marked 非标准域名', () => {
  const ui = fixture();
  assert.equal(ui.isAllowableDomain('file'), false);
  assert.equal(ui.isAllowableDomain('example.com'), true);
  ui.applyActivity(ui.normalizeActivity({ events: [
    { kind: 'dns', domain: 'file', verdict: 'blocked', allowed_now: false },
    { kind: 'flow', domain: 'file', dst: '203.0.113.5', verdict: 'blocked', allowed_now: false }
  ] }));
  assert.equal(ui.activity.events[0].selectable, false);
  assert.equal(ui.activityAllowTarget(ui.activity.events[0]), '');
  assert.equal(ui.activityAllowTarget(ui.activity.events[1]), 'ip:203.0.113.5');
  const rows = ui.node('activity-body').children;
  assert.equal(rows[0].children[9].children[0].textContent, '非标准域名');
  assert.equal(rows[1].children[9].children[0].textContent, '放行');

  ui.actHistory.stats = { days: 7, rows: 1, per_day: [{ day: '2026-11-26', allowed: 0, blocked: 1 }],
    top_blocked: [{ target: 'domain:file', hits: 3, clients: 1, last: 1, name: '', category: '未识别', allowed_now: false }],
    top_allowed: [], clients: [] };
  ui.renderStats();
  const blocked = ui.node('stats-top-blocked').children;
  assert.doesNotMatch(textOf(blocked[0]), /放行$/);
});

test('hasActiveConsoleTransfer pauses overview auto probes during uploads or NAS transfers', () => {
  const ui = fixture();
  assert.equal(ui.hasActiveConsoleTransfer(), false);
  ui.files.uploading = true;
  assert.equal(ui.hasActiveConsoleTransfer(), true);
  ui.files.uploading = false;
  ui.setNasJobs([{ id: 'j1', state: 'transferring' }]);
  assert.equal(ui.hasActiveConsoleTransfer(), true);
  ui.setNasJobs([{ id: 'j1', state: 'done' }]);
  assert.equal(ui.hasActiveConsoleTransfer(), false);
});

test('WebKit loader card shows installed/upstream versions and offers only a real update', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  ui.hostUpdate.data = { supported: true, current: '0.8.1', latest: '0.8.4', available: true,
    checked_at: 1796038221, check_error: '', unit: 'ps5-host.service',
    host_path: '/opt/ps5-host/host.py', release_url: 'https://github.com/itsPLK/ps5-webkit-autoloader/releases/tag/v0.8.4',
    notes: 'supports 3.00-13.60', job: null };
  ui.renderHostUpdate();
  assert.equal(ui.node('host-update-current').textContent, 'v0.8.1');
  assert.match(ui.node('host-update-latest').textContent, /0\.8\.4/);
  assert.equal(ui.node('host-update-unit').textContent, 'ps5-host.service');
  assert.equal(ui.node('host-update-apply').hidden, false);
  assert.match(ui.node('host-update-release').attributes.href, /ps5-webkit-autoloader/);
  ui.hostUpdate.data.available = false;
  ui.renderHostUpdate();
  assert.equal(ui.node('host-update-apply').hidden, true);
  assert.match(ui.node('host-update-latest').textContent, /已是最新/);
});

test('overview refresh rate defaults to 10s and accepts only known intervals', () => {
  const ui = fixture();
  ui.readOverviewRefreshRate();
  assert.equal(ui.getOverviewRefreshMs(), 10000);
  assert.equal(ui.node('overview-refresh-rate').value, '10000');
  ui.setOverviewRefreshRate('30000');
  assert.equal(ui.getOverviewRefreshMs(), 30000);
  assert.equal(ui.node('overview-refresh-rate').value, '30000');
  ui.setOverviewRefreshRate('0');
  assert.equal(ui.getOverviewRefreshMs(), 0);
  ui.setOverviewRefreshRate('nonsense');
  assert.equal(ui.getOverviewRefreshMs(), 10000);
});

test('activity filter segments stay scoped to data-filter, fpkg/usb-extended labels work, and clearHistory renders', async () => {
  const ui = fixture({
    window: { confirm: () => true },
    fetch: async () => ({ ok: true, status: 200, json: async () => ({ removed: 3 }) })
  });
  ui.setAuthenticated(true);
  assert.equal(ui.filesVolumeLabel('usb-extended'), 'USB 扩展存储');
  assert.equal(ui.filesVolumeIcon('usb-extended'), 'i-usb');
  assert.equal(ui.NAS_PACKAGE.test('game.fpkg'), true);
  assert.equal(ui.NAS_PACKAGE.test('game.PKG'), true);
  ui.files.volumes = [{ path: '/mnt/ext0', label: 'USB 扩展存储', kind: 'usb-extended', total: 1000, free: 500 }];
  ui.files.info = { configured: true, reachable: true, host: '192.0.2.5' };
  ui.renderFilesVolumes();
  assert.match(textOf(ui.node('files-volumes')), /USB 扩展存储/);
  ui.actHistory.loaded = true;
  ui.actHistory.events = [event('ip:1', { dst: '1' })];
  await ui.clearHistory();
  assert.equal(ui.actHistory.loaded, true);
  assert.equal(ui.actHistory.events.length, 0);
  assert.match(ui.node('history-summary').textContent, /已显示 0 条/);
  const activitySrc = fs.readFileSync(path.join(process.env.UI_WEB_DIR || path.join(__dirname, '../web'),
    process.env.UI_WEB_DIR ? 'app.js' : 'activity.js'), 'utf8');
  assert.doesNotMatch(activitySrc, /\$\$\('\.segment'\)/);
});

test('cheats manager renders grouped games, filters by format, marks installed repo items, and lists NAS backups', () => {
  const ui = fixture();
  ui.nas.connections = [
    { id: 'ro1', name: '只读盘', protocol: 'smb', host: '192.168.1.10', writable: false },
    { id: 'rw1', name: '主力群晖', protocol: 'smb', host: '192.168.1.20', writable: true }
  ];
  assert.equal(ui.populateNasSelect('cheats-nas-select', '', { requireWritable: true }), 'rw1');
  assert.equal(ui.nasParentPath('/ps5/cheats/backup'), '/ps5/cheats');
  assert.equal(ui.nasParentPath('/ps5'), '/');

  ui.cheatsState.configured = true;
  ui.cheatsState.host = '192.168.1.50';
  ui.cheatsState.totalFiles = 2;
  ui.cheatsState.totalBytes = 4096;
  ui.cheatsState.games = [{
    title_id: 'PPSA01342', name: '恶魔之魂 重制版', platform: 'ps5', versions: ['01.004'], total_size: 4096, file_count: 2,
    files: [
      { format: 'json', name: 'PPSA01342_01.004.json', path: '/data/etaHEN/cheats/json/PPSA01342_01.004.json', size: 2048, version: '01.004' },
      { format: 'shn', name: 'PPSA01342_01.004.shn', path: '/data/etaHEN/cheats/shn/PPSA01342_01.004.shn', size: 2048, version: '01.004' }
    ]
  }];
  ui.cheatsState.installedKeys = new Set(['json:PPSA01342_01.004.json']);
  ui.renderCheatsConsole();
  assert.match(textOf(ui.node('cheats-console-list')), /恶魔之魂 重制版/);
  ui.node('cheats-console-format').value = 'shn';
  ui.renderCheatsConsole();
  assert.match(textOf(ui.node('cheats-console-list')), /PPSA01342_01\.004\.shn/);
  assert.doesNotMatch(textOf(ui.node('cheats-console-list')), /PPSA01342_01\.004\.json/);

  ui.cheatsState.repos = {
    loaded: true, loading: false, total: 1, indexTotal: 100, truncated: false, failed: [], hint: '',
    entries: [{ title_id: 'PPSA01342', title_zh: '恶魔之魂 重制版', game_title: "Demon's Souls", filename: 'PPSA01342_01.004.json', version: '01.004', format: 'json', repo_id: 'etahen', repo_name: 'etaHEN/PS5_Cheats', platform: 'ps5' }]
  };
  ui.renderCheatsRepos();
  assert.match(textOf(ui.node('cheats-repo-body')), /已安装 · 覆盖/);

  ui.cheatsState.nasBackups = {
    loaded: true, loading: false, nas_id: 'rw1', nas_name: '主力群晖', path: '/ps5-cheats-backup',
    has_mirror: true, mirror_formats: ['json', 'shn'],
    backups: [{ name: 'ps5-cheats-20261201-120000.zip', path: '/ps5-cheats-backup/ps5-cheats-20261201-120000.zip', size: 3000, mtime: 1700000000, title_id: '' }]
  };
  ui.renderCheatsNasBackups();
  assert.equal(ui.node('cheats-nas-mirror-card').hidden, false);
  assert.match(textOf(ui.node('cheats-nas-body')), /ps5-cheats-20261201-120000\.zip/);
});

test('saves manager filters by user and platform, flags safety backups, and renders active job progress', () => {
  const ui = fixture();
  assert.equal(ui.savesFormatStamp('20261201-210530'), '2026-12-01 21:05:30');
  ui.savesState.configured = true;
  ui.savesState.host = '192.168.1.50';
  ui.savesState.source = 'usbnet';
  ui.savesState.ftpAvailable = true;
  ui.savesState.ftpPort = 2120;
  ui.savesState.users = ['10000000', '10000001'];
  ui.savesState.saves = [
    { path: '/user/home/10000000/savedata_prospero/PPSA01342', user_id: '10000000', kind: 'ps5', title_id: 'PPSA01342', name: '恶魔之魂 重制版', size: 512000, last_backup: null },
    { path: '/user/home/10000001/savedata/CUSA00900', user_id: '10000001', kind: 'ps4', title_id: 'CUSA00900', name: '血源诅咒', size: 128000, last_backup: { at: 1700000000, nas_name: '主力群晖' } }
  ];
  ui.renderSavesConsole();
  assert.equal(ui.savesVisibleList().length, 2);
  ui.node('saves-platform-filter').value = 'ps5';
  assert.equal(ui.savesVisibleList().length, 1);
  assert.equal(ui.savesVisibleList()[0].title_id, 'PPSA01342');
  ui.node('saves-platform-filter').value = '';
  ui.node('saves-user-filter').value = '10000001';
  assert.equal(ui.savesVisibleList().length, 1);
  assert.equal(ui.savesVisibleList()[0].title_id, 'CUSA00900');

  ui.savesState.nasBackups = {
    loaded: true, loading: false, nas_id: 'rw1', nas_name: '主力群晖', path: '/ps5-saves-backup',
    backups: [{ title_id: 'PPSA01342', name: '恶魔之魂 重制版', user_id: '10000000', kind: 'ps5', stamp: '20261201-210530', before_restore: true, filename: 'PPSA01342_10000000_20261201-210530_beforerestore.zip', path: '/ps5-saves-backup/PPSA01342/PPSA01342_10000000_20261201-210530_beforerestore.zip', size: 10240 }]
  };
  ui.renderSavesNasBackups();
  assert.match(textOf(ui.node('saves-nas-body')), /恢复前保护副本/);

  ui.savesState.jobs = [{ id: 'j1', kind: 'backup', name: '备份存档 · PPSA01342', state: 'running', total: 2, done: 1, failed: 0, bytes_done: 65536, current: 'PPSA01342 (10000000)', error: '', errors: [] }];
  ui.renderSavesJobs();
  assert.equal(ui.node('saves-jobs-panel').hidden, false);
  assert.match(textOf(ui.node('saves-jobs-list')), /备份存档 · PPSA01342/);
});

test('saves auto backup settings toggle detail fields and render schedule and last job status', () => {
  const ui = fixture();
  ui.node('saves-auto-enabled').checked = true;
  ui.node('saves-auto-schedule').value = 'daily';
  ui.syncSavesAutoFields();
  assert.equal(ui.node('saves-auto-time-group').hidden, false);
  assert.equal(ui.node('saves-auto-interval-group').hidden, true);
  assert.equal(ui.node('saves-auto-schedule').disabled, false);

  ui.node('saves-auto-schedule').value = 'interval';
  ui.syncSavesAutoFields();
  assert.equal(ui.node('saves-auto-time-group').hidden, true);
  assert.equal(ui.node('saves-auto-interval-group').hidden, false);

  ui.node('saves-auto-enabled').checked = false;
  ui.syncSavesAutoFields();
  assert.equal(ui.node('saves-auto-close').disabled, true);
  assert.equal(ui.node('saves-auto-schedule').disabled, true);
  assert.equal(ui.node('saves-auto-interval').disabled, true);

  ui.savesState.autoStatus = { enabled: false };
  ui.renderSavesAutoStatus();
  assert.match(textOf(ui.node('saves-auto-status')), /自动备份未启用/);

  ui.savesState.autoStatus = {
    enabled: true, host: '192.168.1.50', probe_ok: true, host_state: 'on',
    game_running: 'PPSA01342', pending: 1, next_run: 1893456000, next_run_due: false,
    last: {
      at: 1700000000, reason: 'game_close', title_id: 'PPSA01342', state: 'queued',
      error: '', job_id: 'j1', job_state: 'done', job_total: 2, job_error: ''
    }
  };
  ui.renderSavesAutoStatus();
  const text = textOf(ui.node('saves-auto-status'));
  assert.match(text, /正在游玩 PPSA01342（退出后自动备份）/);
  assert.match(text, /下次定时备份/);
  assert.match(text, /1 个游戏退出备份等待中/);
  assert.match(text, /上次自动备份/);
  assert.match(text, /游戏退出 · PPSA01342 · 已加入队列（任务已完成） · 2 个存档/);
});

test('ps5 profile account panel renders activation slots, np-fake-signin readiness, and undo state', () => {
  const ui = fixture();
  const host = { ip: '192.168.1.50', online: true };
  ui.ps5ProfileState.data = {
    ok: true, host: host.ip, username: 'User1',
    slots: [{ slot: 1, name: 'User1', id: '0x1122334455667788', id_b64: 'iHdmVUQzIhE=', activated: true, offline_activated: true }],
    readiness: { kind: 'signed_in', username: 'User1', slot: 1, uid: 123 },
    np_state: { slot: 1, uid_hex: '0x19DB99B1', online_id: 'User1', auth_dat: true, config_dat: true, backup: true, login_flag: 0x1002 },
    undo: 'restore', slot_warning: '',
    payload: { available: true, filename: 'np-fake-signin-ps5.elf', size: 119872, source: 'github' }
  };
  ui.renderPs5AccountBody(host);
  assert.match(textOf(ui.node('ps5-account-slots-body')), /iHdmVUQzIhE=/);
  assert.match(ui.node('ps5-account-readiness').textContent, /假登录数据写入/);
  assert.equal(ui.node('ps5-np-signin').disabled, false);
  assert.equal(ui.node('ps5-np-undo').hidden, false);
});

test('NAS multi-select preserves check order for PKGs/cheats/RARs and allows reordering before serial install', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  ui.files.info = { reachable: true, host: '192.168.1.50' };
  ui.nas.connections = [{ id: 'n1', name: '群晖', protocol: 'smb', host: '192.168.1.20' }];
  ui.nas.activeId = 'n1';
  ui.nas.entries = [
    { name: '01_base.pkg', path: '/g/01_base.pkg', dir: false, size: 1000 },
    { name: '02_patch.fpkg', path: '/g/02_patch.fpkg', dir: false, size: 500 },
    { name: 'CUSA12345 金手指.zip', path: '/g/CUSA12345 金手指.zip', dir: false, size: 200 },
    { name: 'readme.txt', path: '/g/readme.txt', dir: false, size: 10 },
    { name: 'GameA.part01.rar', path: '/g/GameA.part01.rar', dir: false, size: 300 },
    { name: 'GameA.part02.rar', path: '/g/GameA.part02.rar', dir: false, size: 300 },
    { name: 'GameB.rar', path: '/g/GameB.rar', dir: false, size: 400 }
  ];

  // Check in custom order: patch -> base -> cheat -> unrelated file
  ui.nas.selected.add('/g/02_patch.fpkg');
  ui.nas.selected.add('/g/01_base.pkg');
  ui.nas.selected.add('/g/CUSA12345 金手指.zip');
  ui.nas.selected.add('/g/readme.txt');
  const sel = ui.nasInstallSelection();
  assert.deepEqual(Array.from(sel.items, (it) => it.entry.name), ['02_patch.fpkg', '01_base.pkg', 'CUSA12345 金手指.zip']);
  assert.deepEqual(Array.from(sel.packages, (e) => e.name), ['02_patch.fpkg', '01_base.pkg']);
  assert.deepEqual(Array.from(sel.cheats, (e) => e.name), ['CUSA12345 金手指.zip']);
  assert.deepEqual(Array.from(sel.ignored, (e) => e.name), ['readme.txt']);
  ui.updateNasControls();
  assert.equal(ui.node('nas-install').disabled, false);
  assert.equal(ui.node('nas-install-label').textContent, '顺序安装（3）');

  // Open dialog and reorder base ahead of patch, then remove cheat
  ui.openNasInstallDialog(sel.items, { ignored: sel.ignored.length, clearSelection: true });
  assert.equal(ui.node('nas-install-dialog').open, true);
  assert.match(ui.node('nas-install-note').textContent, /已自动忽略 1 个/);
  ui.moveNasInstallItem(1, -1);
  assert.deepEqual(Array.from(ui.nasInstall.items, (it) => it.entry.name), ['01_base.pkg', '02_patch.fpkg', 'CUSA12345 金手指.zip']);
  ui.removeNasInstallItem(2);
  assert.deepEqual(Array.from(ui.nasInstall.items, (it) => it.entry.name), ['01_base.pkg', '02_patch.fpkg']);
  assert.match(ui.node('nas-install-title').textContent, /按顺序安装 2 个 PKG/);

  // Multi-RAR selection deduplicates same-group volumes and preserves order across archives
  ui.nas.selected.clear();
  ui.nas.selected.add('/g/GameB.rar');
  ui.nas.selected.add('/g/GameA.part01.rar');
  ui.nas.selected.add('/g/GameA.part02.rar');
  assert.deepEqual(Array.from(ui.nasArchiveSelections(), (e) => e.name), ['GameB.rar', 'GameA.part01.rar']);
  ui.updateNasControls();
  assert.equal(ui.node('nas-extract').disabled, false);
  assert.equal(ui.node('nas-extract-label').textContent, '解压安装（2）');
  ui.nas.selected.add('/g/readme.txt');
  assert.deepEqual(Array.from(ui.nasArchiveSelections()), [], 'mixed non-archive disables extract batch');
});

test('PKG install deduplicates console shadow copy/transfer tasks and avoids double-counting total speed', async () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  const MB = 1048576;
  // 1 PKG install running in nasJobs + shadow /fs/job (kind=pkg) + shadow /fs/transfers (copy + pkg)
  ui.setNasJobs([{
    id: 'pkg1', kind: 'package', name: 'CUSA12345.pkg', paths: ['/g/CUSA12345.pkg'], source: '群晖',
    host: '192.168.1.50', state: 'running', phase: 'transfer',
    bytes_done: 500 * MB, bytes_total: 1000 * MB, speed: 100 * MB, elapsed: 5, eta: 5, errors: []
  }]);
  ui.files.job = ui.normalizeFilesJob({
    kind: 'pkg', state: 'running', name: 'CUSA12345.pkg', done: 500 * MB, total: 1000 * MB, speed: 100 * MB
  });
  ui.files.transfers = ui.normalizeFilesTransfers({
    transfers: [
      { id: 't1', kind: 'copy', name: 'CUSA12345.pkg', size: 1000 * MB, done: 500 * MB, state: 'active', speed: 100 },
      { id: 't2', kind: 'pkg', name: 'abcdef0123456789abcdef.pkg', size: 1000 * MB, done: 500 * MB, state: 'active', speed: 100 }
    ]
  });

  const tasks = ui.filesTransferTasks();
  assert.equal(tasks.length, 1, 'only the authoritative PKG install task should be shown');
  assert.equal(tasks[0].kind, 'package');
  assert.equal(tasks[0].speed, 100 * MB);

  ui.renderFilesTransfers();
  assert.equal(ui.node('xfer-pill-title').textContent, '1 个任务进行中 · 50%');
  assert.match(ui.node('xfer-pill-sub').textContent, /^100\.0 MB\/s/);
  assert.equal(ui.node('xfer-panel-sub').textContent, '1 个进行中 · 100.0 MB/s');

  // Serial PKG queue: 1 running + 2 queued should report running vs queued and not sum queued speeds
  ui.mergeNasJobs([
    { id: 'pkg2', kind: 'package', name: '02_patch.pkg', paths: ['/g/02_patch.pkg'], source: '群晖',
      host: '192.168.1.50', state: 'queued', phase: 'prepare',
      bytes_done: 0, bytes_total: 200 * MB, speed: 50 * MB, elapsed: 0, eta: null, errors: [] },
    { id: 'pkg3', kind: 'package', name: '03_dlc.pkg', paths: ['/g/03_dlc.pkg'], source: '群晖',
      host: '192.168.1.50', state: 'queued', phase: 'prepare',
      bytes_done: 0, bytes_total: 300 * MB, speed: 0, elapsed: 0, eta: null, errors: [] }
  ]);
  assert.deepEqual(Array.from(ui.getNasJobs(), (j) => j.id), ['pkg1', 'pkg2', 'pkg3'], 'mergeNasJobs keeps FIFO active order');
  ui.renderFilesTransfers();
  assert.match(ui.node('xfer-pill-title').textContent, /1 个进行中 · 2 个排队/);
  assert.match(ui.node('xfer-pill-sub').textContent, /^100\.0 MB\/s/);
  assert.equal(ui.node('xfer-panel-sub').textContent, '1 个进行中 · 2 个排队 · 100.0 MB/s');

  // Promote/install phase reports 0 transfer speed
  ui.setNasJobs([{
    id: 'pkg1', kind: 'package', name: 'CUSA12345.pkg', paths: ['/g/CUSA12345.pkg'], source: '群晖',
    host: '192.168.1.50', state: 'running', phase: 'install',
    bytes_done: 1000 * MB, bytes_total: 1000 * MB, speed: 100 * MB, elapsed: 12, eta: 2, errors: []
  }]);
  assert.equal(ui.filesTransferTasks()[0].speed, 0);

  // Migrate and NAS/extract/backup jobs also deduplicate console-side shadow tasks
  ui.setNasJobs([{
    id: 'mig1', kind: 'migrate', name: 'PPSA01234', paths: ['/data/games/PPSA01234'], target: '/mnt/ext0/games/PPSA01234',
    state: 'running', phase: 'copy', bytes_done: 200 * MB, bytes_total: 1000 * MB, speed: 90 * MB, elapsed: 2, eta: 9, errors: []
  }]);
  ui.files.job = ui.normalizeFilesJob({ kind: 'copy', state: 'copying', name: '.migrate-PPSA01234', done: 200 * MB, total: 1000 * MB, speed: 90 * MB });
  ui.files.transfers = ui.normalizeFilesTransfers({
    transfers: [{ id: 'm1', kind: 'copy', name: '.migrate-PPSA01234', size: 1000 * MB, done: 200 * MB, state: 'active', speed: 90 }]
  });
  assert.equal(ui.filesTransferTasks().length, 1, 'migrate hides shadow /fs/job and /fs/transfers');

  ui.setNasJobs([{
    id: 'ext1', kind: 'extract', name: 'Game.rar', source: '群晖', dest: '/mnt/ext0/games', mode: 'install',
    state: 'running', current: 'eboot.bin', bytes_done: 50 * MB, bytes_total: 100 * MB, speed: 60 * MB, elapsed: 1, eta: 1, errors: []
  }]);
  ui.files.job = null;
  ui.files.transfers = ui.normalizeFilesTransfers({
    transfers: [
      { id: 'u1', kind: 'upload', name: 'eboot.bin', path: '/mnt/ext0/games/.extract-ext1/eboot.bin', client: 'ps5manage', size: 50 * MB, done: 25 * MB, state: 'active', speed: 60 },
      { id: 'u2', kind: 'upload', name: 'external.bin', client: 'other-client', size: 10 * MB, done: 5 * MB, state: 'active', speed: 10 }
    ]
  });
  const extTasks = ui.filesTransferTasks();
  assert.equal(extTasks.length, 2, 'ps5manage shadow upload is hidden while unrelated external client transfer remains visible');
  assert.deepEqual(Array.from(extTasks, (t) => t.kind), ['extract', 'remote']);

  // Standalone manual PS5 copy keeps 1 copy-job card and borrows speed from matching remote transfer
  ui.setNasJobs([]);
  ui.files.job = ui.normalizeFilesJob({ kind: 'copy', state: 'copying', name: 'movie.mkv', done: 100 * MB, total: 500 * MB, speed: 0 });
  ui.files.jobActive = true;
  ui.files.transfers = ui.normalizeFilesTransfers({
    transfers: [{ id: 'c1', kind: 'copy', name: 'movie.mkv', size: 500 * MB, done: 100 * MB, state: 'active', speed: 80 }]
  });
  const manual = ui.filesTransferTasks();
  assert.equal(manual.length, 1);
  assert.equal(manual[0].key, 'copy-job');
  assert.equal(manual[0].speed, 80 * MB);

  // Clearing finished PS5 job and remote transfer remembers them so polling cannot resurrect them
  ui.files.job = ui.normalizeFilesJob({ kind: 'copy', state: 'done', name: 'movie.mkv', done: 500 * MB, total: 500 * MB, speed: 0 });
  ui.files.jobActive = false;
  ui.files.transfers = ui.normalizeFilesTransfers({
    transfers: [{ id: 'c2', kind: 'download', name: 'other.bin', size: 100, done: 100, state: 'done', speed: 0 }]
  });
  await ui.clearFilesTransfers();
  // Simulate next poll returning the same terminal PS5 job and remote transfer
  ui.files.job = ui.normalizeFilesJob({ kind: 'copy', state: 'done', name: 'movie.mkv', done: 500 * MB, total: 500 * MB, speed: 0 });
  ui.files.transfers = ui.normalizeFilesTransfers({
    transfers: [{ id: 'c2', kind: 'download', name: 'other.bin', size: 100, done: 100, state: 'done', speed: 0 }]
  });
  assert.equal(ui.filesTransferTasks().length, 0, 'cleared terminal console jobs stay hidden');
});

test('NAS game library: kinds, counts, icon URL, open-folder action and row menu', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  const data = ui.normalizeLibrary({
    source: 'nas', nas_id: 'n1', nas_name: '家里 NAS', root: '/games',
    games: [
      { title: 'PPSA00001', name: 'Game', folder: 'PPSA00001', path: '/games/PPSA00001', volume_label: '家里 NAS', platform: 'PS5', size: null, kind: 'folder', scan_root: '/games', source: 'nas', nas_id: 'n1' },
      { name: 'CUSA00002.pkg', title: 'CUSA00002', path: '/games/CUSA00002.pkg', kind: 'package', size: 20, volume_label: '家里 NAS', scan_root: '/games', source: 'nas', nas_id: 'n1' },
      { name: 'Old', path: '/games/Old.part01.rar', kind: 'archive', parts: 2, size: 5, volume_label: '家里 NAS', scan_root: '/games', source: 'nas', nas_id: 'n1' }
    ]
  }, 'nas');
  assert.equal(data.source, 'nas');
  assert.equal(data.nasId, 'n1');
  assert.equal(data.root, '/games');
  assert.deepEqual(data.games.map((game) => game.kind), ['folder', 'package', 'archive']);
  Object.assign(ui.library, data, { loaded: true });
  assert.equal(ui.libraryCounts(), '1 个游戏文件夹、1 个 PKG、1 个压缩包');
  const labels = (card) => {
    const out = [];
    const walk = (node) => { if (node.tagName === 'button') out.push(node.textContent); node.children.forEach(walk); };
    walk(card);
    return out;
  };
  const [folder, pkg, archive] = data.games.map((game) => ui.libraryCard(game));
  assert.deepEqual(labels(folder), ['计算大小', '打开文件夹']);
  assert.match(folder.children[0].src, /\/api\/library\/nas\/icon\?id=n1&path=%2Fgames%2FPPSA00001/);
  assert.equal(pkg.children[0].tagName, 'span', 'packages have no cover request');
  assert.match(textOf(pkg), /PKG 安装包/);
  assert.match(textOf(archive), /RAR 压缩包（2 个分卷）/);
  ui.node('library-search').value = 'cusa';
  assert.deepEqual(ui.libraryVisible().map((game) => game.name), ['CUSA00002.pkg']);
  ui.node('library-search').value = '';
  assert.equal(ui.libraryVisible().length, 3, 'NAS filter ignores the PS5 path select');

  const row = ui.nasRow({ name: 'movie.mkv', path: '/movies/movie.mkv', dir: false, size: 1, mtime: 0 });
  let menu = null;
  const walk = (node) => {
    if (node.tagName === 'button' && node.dataset && node.dataset.nasMenuButton === '/movies/movie.mkv') menu = node;
    (node.children || []).forEach(walk);
  };
  walk(row);
  assert.ok(menu, 'every NAS row exposes its own action menu');
  assert.equal(row.children.length, 5, 'checkbox, name, size, time, actions');
});


test('file manager keeps NAS reachable when the PS5 file service is offline', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  ui.files.info = { configured: true, reachable: false, host: '192.0.2.5', hosts: [] };
  ui.files.loaded = true;
  ui.files.mode = 'ps5';
  ui.renderFiles();
  assert.equal(ui.node('files-main').hidden, false, 'the layout stays visible so the NAS rail is reachable');
  assert.equal(ui.node('files-unreachable').hidden, false);
  assert.equal(ui.node('files-ps5-content').hidden, true, 'PS5 browsing controls stay hidden while offline');
  assert.match(textOf(ui.node('files-volumes')), /PS5 存储/);

  ui.nas.loaded = true;
  ui.nas.connections = [{ id: 'n1', name: '家里 NAS', protocol: 'smb', host: '192.168.1.20', writable: true, write_checked: 1700000000 }];
  ui.nas.activeId = 'n1';
  ui.nas.path = '/games';
  ui.files.mode = 'nas';
  ui.renderFiles();
  assert.equal(ui.node('files-nas-pane').hidden, false);
  assert.equal(ui.node('files-ps5-pane').hidden, true);
  assert.match(textOf(ui.node('nas-list')), /家里 NAS/);
  assert.match(textOf(ui.node('nas-list')), /可写/);
  ui.updateNasControls();
  assert.equal(ui.node('nas-upload').disabled, false, 'NAS upload stays available without a console');
  assert.equal(ui.node('nas-send').disabled, true, 'sending to the offline PS5 is disabled');
});

test('game library page switches between PS5 and NAS sources', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  ui.nas.loaded = true;
  ui.nas.connections = [{ id: 'n1', name: '家里 NAS', protocol: 'smb', host: '192.168.1.20', writable: true, write_checked: 1700000000 }];
  Object.assign(ui.library, ui.normalizeLibrary({
    source: 'nas', nas_id: 'n1', nas_name: '家里 NAS', root: '/games',
    games: [{ name: 'Old', path: '/games/Old.part01.rar', kind: 'archive', parts: 2, size: 5, volume_label: '家里 NAS', scan_root: '/games', source: 'nas', nas_id: 'n1' }],
    scan_paths: [{ path: '/games', volume_label: '家里 NAS', exists: true, games: 1 }],
    scan_config: { source: 'nas', depth: 3 }
  }, 'nas'), { loaded: true });
  ui.renderLibrary();
  assert.equal(ui.node('library-source-nas').attributes['aria-pressed'], 'true');
  assert.equal(ui.node('library-source-ps5').attributes['aria-pressed'], 'false');
  assert.equal(ui.node('library-nas-controls').hidden, false);
  assert.equal(ui.node('library-volume').hidden, true);
  assert.equal(ui.node('library-migrate').hidden, true, 'PS5-only migration is hidden for NAS');
  assert.equal(ui.node('library-uninstall').hidden, true, 'PS5-only uninstall is hidden for NAS');
  assert.match(textOf(ui.node('library-summary')), /NAS 家里 NAS · \/games · 1 个压缩包/);
  assert.match(textOf(ui.node('library-scan-note')), /最多向下 3 层/);
  assert.match(textOf(ui.node('library-grid')), /Old/);
  assert.equal(ui.node('library-nas-select').children.length, 1);
  assert.equal(ui.node('library-nas-select').children[0].textContent, '家里 NAS');

  ui.library.source = 'ps5';
  Object.assign(ui.library, ui.normalizeLibrary({ host: '192.0.2.5', games: [] }), { source: 'ps5', loaded: true });
  ui.renderLibrary();
  assert.equal(ui.node('library-source-ps5').attributes['aria-pressed'], 'true');
  assert.equal(ui.node('library-nas-controls').hidden, true);
  assert.equal(ui.node('library-migrate').hidden, false);
});


test('proxy settings summary distinguishes page, environment, direct and error states', () => {
  const ui = fixture();
  assert.equal(ui.proxyModeLabel({ configured: true, effective_mode: 'socks5' }), 'SOCKS5');
  assert.equal(ui.proxyModeLabel({ configured: true, effective_mode: 'http' }), 'HTTP');
  assert.equal(ui.proxyModeLabel({ mode: 'direct' }), '直连');
  assert.match(ui.proxySummary({ configured: true, effective_mode: 'http', url: 'http://***@192.168.1.2:3128', source: 'settings' }),
    /HTTP 代理 http:\/\/\*\*\*@192\.168\.1\.2:3128 · 来自页面配置/);
  assert.match(ui.proxySummary({ configured: true, effective_mode: 'socks5', url: 'socks5://192.168.1.2:1080', source: 'environment', variable: 'HTTPS_PROXY' }),
    /SOCKS5 代理 socks5:\/\/192\.168\.1\.2:1080 · 来自环境变量 HTTPS_PROXY/);
  assert.match(ui.proxySummary({ configured: false, mode: 'direct' }), /直连（页面设置为不使用代理）/);
  assert.match(ui.proxySummary({ configured: false, mode: 'env' }), /直连（未设置代理环境变量）/);
  assert.match(ui.proxySummary({ configured: false, error: '坏配置' }), /代理配置不可用：坏配置/);
});


test('proxy settings form populates saved values and toggles fields by mode', () => {
  const ui = fixture();
  ui.setAuthenticated(true);
  const data = {
    configured: true, url: 'http://***@192.168.1.10:3128', source: 'settings', mode: 'http',
    effective_mode: 'http', host: '192.168.1.10', port: 3128, username: 'alice',
    has_password: true, credentials_ok: true, variable: 'proxy.json', error: ''
  };
  ui.proxyState.data = data;
  ui.populateProxyForm(data);
  assert.equal(ui.node('proxy-mode').value, 'http');
  assert.equal(ui.node('proxy-host').value, '192.168.1.10');
  assert.equal(ui.node('proxy-port').value, '3128');
  assert.equal(ui.node('proxy-username').value, 'alice');
  assert.equal(ui.node('proxy-password').value, '', 'password is never sent back to the page');
  assert.match(ui.node('proxy-password').placeholder, /留空/);
  assert.equal(ui.node('proxy-host').disabled, false);
  const values = ui.proxyValues();
  assert.equal(values.mode, 'http');
  assert.equal(values.keep_password, true);
  ui.renderProxy();
  assert.equal(ui.node('proxy-state').textContent, 'HTTP');
  assert.match(ui.node('proxy-current').textContent, /当前生效：HTTP 代理 http:\/\/\*\*\*@192\.168\.1\.10:3128 · 来自页面配置/);
  assert.match(ui.node('proxy-hint').textContent, /已保存密码/);

  ui.node('proxy-mode').value = 'env';
  ui.syncProxyFields();
  assert.equal(ui.node('proxy-host').disabled, true);
  assert.equal(ui.node('proxy-password').disabled, true);
  assert.match(ui.node('proxy-hint').textContent, /环境变量/);
  ui.node('proxy-mode').value = 'socks5';
  ui.syncProxyFields();
  assert.equal(ui.node('proxy-host').disabled, false);
  assert.match(ui.node('proxy-port').placeholder, /1080/);
});

test('closeDialogNow cancels close animation and dialogsOpen ignores closing dialogs', () => {
  const dlg = new Element('dialog');
  dlg.open = true;
  dlg.dataset.closing = 'true';
  let canceled = false;
  let closedWith = undefined;
  dlg._cancelCloseAnim = () => { canceled = true; delete dlg.dataset.closing; };
  dlg._nativeClose = (val) => { dlg.open = false; closedWith = val; };

  const ui = fixture({
    querySelector: (selector) => {
      if (selector === 'dialog[open]:not([data-closing="true"])') {
        return dlg.open && dlg.dataset.closing !== 'true' ? dlg : null;
      }
      return null;
    }
  });
  assert.equal(ui.dialogsOpen(), false, 'closing dialog should be ignored by dialogsOpen');
  dlg.dataset.closing = 'true';
  ui.closeDialogNow(dlg, 'forced');
  assert.equal(canceled, true, 'close animation should be canceled');
  assert.equal(dlg.dataset.closing, undefined, 'dataset.closing should be cleared');
  assert.equal(dlg.open, false, 'dialog should close immediately');
  assert.equal(closedWith, 'forced');
});

test('allowOneActivity clears activityBusy before post-action refresh runs', async () => {
  const busyDuringRefresh = [];
  let allowSeen = false;
  const ui = fixture({
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    fetch: async (url) => {
      if (url === '/api/allow') {
        allowSeen = true;
        return { ok: true, status: 200, json: async () => ({ ok: true, added: ['example.com'], merged_wildcards: [] }) };
      }
      if (url === '/api/state' || url === '/api/activity') {
        busyDuringRefresh.push({ url, busy: ui.getActivityBusy() });
        return { ok: true, status: 200, json: async () => ({ ok: true, events: [], config: { domains: [], networks: [], upstream_dns: '1.1.1.1' } }) };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
  });
  ui.setAuthenticated(true);
  const btn = new Element('button');
  await ui.allowOneActivity('domain:example.com', btn, event('domain:example.com', { domain: 'example.com' }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(allowSeen, true);
  assert.ok(busyDuringRefresh.length >= 1, 'post-action refresh should have fired');
  assert.ok(busyDuringRefresh.every((entry) => entry.busy === false),
    `activityBusy must be false during post-action refresh, got ${JSON.stringify(busyDuringRefresh)}`);
});

test('addPs5Host clears ps5Busy before refreshing hosts and toggles ps5-add-button for add', async () => {
  let busyDuringAdd = null;
  let addBtnDisabledDuringAdd = null;
  let busyDuringRefresh = null;
  const ui = fixture({
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    fetch: async (url) => {
      if (url === '/api/ps5/add') {
        busyDuringAdd = ui.getPs5Busy();
        addBtnDisabledDuringAdd = ui.node('ps5-add-button').disabled;
        return { ok: true, status: 200, json: async () => ({ ok: true }) };
      }
      if (url === '/api/ps5') {
        busyDuringRefresh = ui.getPs5Busy();
        return { ok: true, status: 200, json: async () => ({ ok: true, hosts: [] }) };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
  });
  ui.setAuthenticated(true);
  await ui.addPs5Host('192.168.1.88');
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(busyDuringAdd, true);
  assert.equal(addBtnDisabledDuringAdd, true, 'ps5-add-button should be disabled while kind === add');
  assert.equal(busyDuringRefresh, false, 'ps5Busy must be cleared before post-add refreshPs5()');
  assert.equal(ui.node('ps5-add-button').disabled, false);
});

test('queueFilesUpload captures target ps5Dir at enqueue time', () => {
  class FakeXHR {
    constructor() { this.upload = {}; this.status = 0; this.responseText = ''; }
    open() {}
    setRequestHeader() {}
    send() { /* keep pending so we can inspect queued task state */ }
    abort() {}
  }
  const ui = fixture({
    XMLHttpRequest: FakeXHR,
    performance: { now: () => 0 },
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {}
  });
  ui.setAuthenticated(true);
  ui.files.path = '/data/first';
  ui.files.entries = [];
  ui.queueFilesUpload([{ name: 'test.bin', size: 12 }]);
  ui.files.path = '/data/second';
  assert.equal(ui.files.uploads.length, 1);
  assert.equal(ui.files.uploads[0].ps5Dir, '/data/first', 'task.ps5Dir must keep original directory');
});

test('refreshSavesJobs guards overlapping requests and reschedules after transient error', async () => {
  const scheduled = [];
  let releaseFirst;
  let callCount = 0;
  const ui = fixture({
    setTimeout: (fn, ms) => {
      if (ms < 10000) scheduled.push({ fn, ms });
      return scheduled.length + 100;
    },
    clearTimeout: () => {},
    fetch: async () => {
      callCount += 1;
      if (callCount === 1) {
        await new Promise((resolve) => { releaseFirst = resolve; });
        return { ok: true, status: 200, json: async () => ({ jobs: [{ id: 'j1', state: 'running', kind: 'backup', host: '1.2.3.4', items: [] }] }) };
      }
      return { ok: false, status: 500, json: async () => ({ error: 'temporary' }) };
    }
  });
  ui.setAuthenticated(true);
  ui.setCurrentSection('saves');
  const first = ui.refreshSavesJobs();
  await ui.refreshSavesJobs(); // should be ignored while first is in flight
  assert.equal(callCount, 1, 'overlapping refreshSavesJobs call must be ignored');
  releaseFirst();
  await first;
  assert.equal(ui.savesState.hadActiveJob, true);
  assert.equal(scheduled.length, 1, 'active job should schedule next poll');

  // Second call fails transiently while hadActiveJob is true -> still reschedules backoff poll
  await ui.refreshSavesJobs();
  assert.equal(callCount, 2);
  assert.equal(scheduled.length, 2, 'transient error with active job must reschedule poll');
  assert.ok(scheduled[1].ms > scheduled[0].ms, 'error retry should back off');
});
