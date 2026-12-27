import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class DownloadsUiTests(unittest.TestCase):
    def run_node(self, script):
        result = subprocess.run([shutil.which('node'), '-e', script], cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_page_assembly_includes_downloads_workspace_and_methods(self):
        self.run_node(r'''
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
let root;
const context = {window: {TgcsApi: {}, TgcsUi: {}, location: {hash: '#downloads'}}, Vue: {createApp(options) {root = options; return {mount() {}};}}};
vm.createContext(context);
for (const file of ['static/ui-components.js', 'static/help-hint.js', 'static/components/downloads.js', 'static/app.js']) {
  vm.runInContext(require('./tests/frontend_assets.cjs').read(file), context, {filename: file});
}
vm.runInContext(require('./tests/frontend_assets.cjs').read('static/app-methods.js'), context);
assert.equal(root.data().workspaceSection, 'downloads');
assert.ok(root.components.DownloadsPanel);
assert.equal(typeof context.window.TgcsAppMethods.loadDownloads, 'function');
assert.equal(typeof context.window.TgcsAppMethods.saveDownload, 'function');
const html = fs.readFileSync('static/index.html', 'utf8');
assert.ok(html.includes('id="workspace-downloads"'));
assert.ok(html.includes('static/methods/downloads.js'));
assert.ok(html.includes('static/components/downloads.js'));
''')

    def run_with_api(self, script):
        self.run_node(r'''
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
let root;
const context = {window: {TgcsApi: {}, TgcsUi: {}, location: {hash: '#downloads'}}, Vue: {createApp(options) {root = options; return {mount() {}};}}, URLSearchParams};
vm.createContext(context);
for (const file of ['static/ui-components.js', 'static/help-hint.js', 'static/components/downloads.js', 'static/app.js']) {
  vm.runInContext(require('./tests/frontend_assets.cjs').read(file), context, {filename: file});
}
''' + script)

    def test_subscription_payload_is_normalized_and_validated(self):
        self.run_with_api(r'''
(async () => {
  context.window.TgcsApi = {postJson: async (url, value) => {payload = value; return {status: 'success', message: 'saved'};}, ensureSuccess: value => value};
  vm.runInContext(require('./tests/frontend_assets.cjs').read('static/app-methods.js'), context);
  let payload, errors = [];
  const state = {...root.data(), ...context.window.TgcsAppMethods, ...root.components.DownloadsPanel.methods, ...root.components.DownloadsPanel.computed, downloadSaving: false, editingDownload: null, showToast: message => errors.push(message), handleApiError(error, fallback) {errors.push(fallback);}, cancelDownloadEdit() {}, refreshDownloads: async () => {}};
  for (const [name, getter] of Object.entries(root.components.DownloadsPanel.computed)) Object.defineProperty(state, name, {get: () => getter.call(state)});
  Object.assign(state.downloadForm, {source: ' @example ', source_type: 'channel', folder: ' Movies ', mode: 'bad', history: 'range', start_id: '20', end_id: '10', media_types: ['video', ''], include_extensions: '.MP4, mkv;;zip', exclude_extensions: ' exe ', min_bytes: '1', max_bytes: '2', save_caption: true});
  await state.saveDownload();
  assert.deepEqual(errors, ['起始消息 ID 不能大于结束消息 ID']);
  assert.equal(state.downloadSaving, false);
  Object.assign(state.downloadForm, {start_id: '10', end_id: '20'});
  await state.saveDownload();
  assert.equal(JSON.stringify(payload), JSON.stringify({source: '@example', source_type: 'channel', folder: 'Movies', mode: 'both', history: 'range', start_id: 10, end_id: 20, media_types: ['video'], include_extensions: ['mp4', 'mkv', 'zip'], exclude_extensions: ['exe'], min_bytes: 1, max_bytes: 2, save_caption: true}));
  assert.equal(state.downloadSaving, false);
  state.downloadForm.source = '';
  await state.saveDownload();
  assert.deepEqual(errors.slice(-1), ['请填写频道或私聊的 ID、@用户名或 t.me 链接']);
})().catch(error => {console.error(error); process.exitCode = 1;});
''')

    def test_saved_and_private_sources_submit_and_edit_preserve_type(self):
        self.run_with_api(r'''
(async () => {
  let posted = [], putBody = null;
  context.window.TgcsApi = {
    postJson: async (url, value) => {posted.push(value); return {status: 'success', message: 'saved'};},
    requestJson: async (url, options) => {putBody = options.json; return {status: 'success', message: 'saved'};},
    ensureSuccess: value => value
  };
  vm.runInContext(require('./tests/frontend_assets.cjs').read('static/app-methods.js'), context);
  let errors = [];
  const state = {...root.data(), ...context.window.TgcsAppMethods, ...root.components.DownloadsPanel.methods, ...root.components.DownloadsPanel.computed, downloadSaving: false, editingDownload: null, showToast: message => errors.push(message), handleApiError(error, fallback) {errors.push(fallback);}, cancelDownloadEdit() {}, refreshDownloads: async () => {}};
  for (const [name, getter] of Object.entries(root.components.DownloadsPanel.computed)) Object.defineProperty(state, name, {get: () => getter.call(state)});

  Object.assign(state.downloadForm, {source_type: 'saved', source: '', media_types: ['video']});
  await state.saveDownload();
  assert.equal(posted.length, 1);
  assert.equal(posted[0].source_type, 'saved');
  assert.equal(posted[0].source, '');

  Object.assign(state.downloadForm, {source_type: 'private', source: '  ', media_types: ['video']});
  await state.saveDownload();
  assert.equal(posted.length, 1);
  assert.equal(errors.at(-1), '请填写私聊对象的用户 ID、@用户名或 t.me 链接');

  Object.assign(state.downloadForm, {source: ' https://t.me/friend123 '});
  await state.saveDownload();
  assert.equal(posted.length, 2);
  assert.equal(posted[1].source_type, 'private');
  assert.equal(posted[1].source, 'https://t.me/friend123');

  state.editingDownload = {id: 5, source_type: 'private', source: '@friend123'};
  state.downloadForm.source_type = 'saved';
  state.downloadForm.source = 'hacked';
  await state.saveDownload();
  assert.equal(putBody.source_type, 'private');
  assert.equal(putBody.source, '@friend123');

  assert.equal(state.sourceTypeLabel({source_type: 'saved'}), '收藏夹');
  assert.equal(state.sourceDisplay({source_type: 'saved', source: 'saved'}), '收藏夹');
})().catch(error => {console.error(error); process.exitCode = 1;});
''')

    def test_download_refreshes_are_request_scoped_and_switch_clears_state(self):
        self.run_with_api(r'''
(async () => {
  context.window.TgcsApi = {getJson: async url => {urls.push(url); return url.includes('/tasks') ? tasks.promise : summary.promise;}, ensureSuccess: value => value};
  vm.runInContext(require('./tests/frontend_assets.cjs').read('static/app-methods.js'), context);
  const summary = {promise: null, resolve: null}, tasks = {promise: null, resolve: null};
  for (const channel of [summary, tasks]) channel.promise = new Promise((yes) => {channel.resolve = yes;});
  let urls = [];
  const state = {...root.data(), ...context.window.TgcsAppMethods, ...root.components.DownloadsPanel.methods, ...root.components.DownloadsPanel.computed, workspaceSection: 'downloads', downloadItems: [{id: 1}], downloadTotal: 3, downloadPage: 1, handleApiError() {}, downloadsSettingsDirty: false, downloadServerSettings: {poll_seconds: 7}};
  for (const [name, getter] of Object.entries(root.components.DownloadsPanel.computed)) Object.defineProperty(state, name, {get: () => getter.call(state)});
  const firstSummary = state.loadDownloads(), firstTasks = state.loadDownloadTasks();
  state.downloadsRequest++; state.downloadsTasksRequest++;
  summary.resolve({status: 'success', authorized: true, subscriptions: [], stats: {}, active: [], settings: {poll_seconds: 7}, warning: ''});
  tasks.resolve({status: 'success', items: [], total: 0});
  await firstSummary; await firstTasks;
  assert.equal(state.downloads.authorized, false, 'an older download summary must not overwrite a newer account state');
  assert.equal(state.downloadTotal, 3, 'an older task page must not overwrite a newer request');
  state.resetDownloadsForAccountSwitch();
  assert.equal(state.downloads.authorized, false);
  assert.equal(state.downloadItems.length, 0);
  assert.equal(state.downloadTotal, 0);
  let intervalFn = null;
  context.setTimeout = (fn, delay) => {intervalFn = fn; state.intervalDelay = delay; return 31;};
  context.clearTimeout = (id) => {state.clearedTimer = id;};
  context.window.TgcsApi.getJson = async url => {urls.push(url); return url.includes('/tasks') ? {status: 'success', items: [], total: 0} : {status: 'success', authorized: true, subscriptions: [], stats: {downloading: state.downloads.stats.downloading}, active: [], settings: {poll_seconds: 7}, warning: ''};};
  Object.assign(state, {currentView: 'home', isSinglePage: true, setupStatus: {needs_setup: false}, downloads: {stats: {downloading: 0}}});
  state.startDownloadsPolling();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(state.downloadsTimer, 31);
  assert.equal(state.intervalDelay, 5000, 'idle polling uses a short UI refresh interval, not Telegram poll_seconds');
  state.stopDownloadsPolling();
  assert.equal(state.downloadsTimer, null);
  assert.equal(state.clearedTimer, 31);
  state.downloads.stats.downloading = 1;
  state.startDownloadsPolling();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(state.intervalDelay, 1500, 'active downloads refresh progress quickly');
  urls = [];
  const pendingTick = intervalFn();
  await pendingTick;
  assert.equal(urls.filter(url => url === '/api/downloads').length, 1);
  assert.equal(urls.filter(url => url.startsWith('/api/downloads/tasks?view=queue&page=1&limit=30')).length, 1);
  state.stopDownloadsPolling();
})().catch(error => {console.error(error); process.exitCode = 1;});
''')

    def test_pagination_uses_component_state_and_shows_task_errors(self):
        self.run_with_api(r'''
(async () => {
  context.window.TgcsApi = {getJson: async url => {requestedPages.push(Number(new URLSearchParams(url.split('?')[1]).get('page'))); return {status: 'success', items: [{id: 1, error: '网络中断'}], total: 61};}, ensureSuccess: value => value};
  vm.runInContext(require('./tests/frontend_assets.cjs').read('static/app-methods.js'), context);
  let requestedPages = [];
  const state = {...root.data(), ...context.window.TgcsAppMethods, ...root.components.DownloadsPanel.methods, ...root.components.DownloadsPanel.computed, downloadsView: 'queue', downloadPage: 1, downloadLoading: false, handleApiError() {}};
  for (const [name, getter] of Object.entries(root.components.DownloadsPanel.computed)) Object.defineProperty(state, name, {get: () => getter.call(state)});
  await state.selectDownloadView('records');
  assert.equal(state.downloadsView, 'records');
  assert.equal(state.downloadPage, 1);
  assert.equal(state.downloadItems[0].error, '网络中断');
  await state.loadDownloadTasks(3);
  assert.equal(state.downloadPage, 3);
  assert.deepEqual(requestedPages, [1, 3]);
  await state.selectDownloadView('records', 2);
  assert.equal(state.downloadPage, 2);
  assert.deepEqual(requestedPages, [1, 3, 2]);
  const template = fs.readFileSync('static/components/downloads.js', 'utf8');
  assert.equal(template.includes('$route'), false);
  assert.ok(template.includes('download-error-row'));
  assert.ok(root.components.DownloadsPanel.props.includes('downloadPage'), 'pagination page must come from a prop so child page and parent downloadPage stay in sync');
  assert.ok(fs.readFileSync('static/index.html', 'utf8').includes(':download-page="downloadPage"'));
  await state.selectDownloadView('records', 3);
  assert.equal(state.downloadPage, 3, 'next page handler advances real parent downloadPage');
  assert.equal(pagerPage(state), 3);
  await state.selectDownloadView('records', 2);
  assert.equal(pagerPage(state), 2, 'previous page handler moves back and enables prev button');
})().catch(error => {console.error(error); process.exitCode = 1;});
function pagerPage(st) { return root.components.DownloadsPanel.computed.page.call(st); }
''')

    def test_saved_download_settings_do_not_overwrite_unsaved_draft(self):
        self.run_with_api(r'''
(async () => {
  context.window.TgcsApi = {requestJson: async (url, options) => {payload = options.json; return {status: 'success', message: 'saved'};}, ensureSuccess: value => value};
  vm.runInContext(require('./tests/frontend_assets.cjs').read('static/app-methods.js'), context);
  let payload;
  const state = {...root.data(), ...context.window.TgcsAppMethods, ...root.components.DownloadsPanel.methods, ...root.components.DownloadsPanel.computed, downloadSaving: false, downloadsSettings: {concurrency: 3, retries: 0, min_free_gb: 20, poll_seconds: 45}, workspaceSection: 'downloads', showToast() {}, loadDownloads: async () => {}, startDownloadsPolling() {}};
  for (const [name, getter] of Object.entries(root.components.DownloadsPanel.computed)) Object.defineProperty(state, name, {get: () => getter.call(state)});
  await state.saveDownloadSettings();
  assert.equal(JSON.stringify(payload), JSON.stringify({concurrency: 3, retries: 0, min_free_gb: 20, poll_seconds: 45}));
  assert.equal(JSON.stringify(state.downloadsSettings), JSON.stringify({concurrency: 3, retries: 0, min_free_gb: 20, poll_seconds: 45}));
})().catch(error => {console.error(error); process.exitCode = 1;});
''')

    def test_download_formatters_and_task_labels(self):
        self.run_with_api(r'''
const state = {...root.data(), ...root.components.DownloadsPanel.methods, ...root.components.DownloadsPanel.computed};
for (const [name, getter] of Object.entries(root.components.DownloadsPanel.computed)) Object.defineProperty(state, name, {get: () => getter.call(state)});
state.downloads.subscriptions = [{id: 7, source: '@movies', title: 'Movies', folder: ' Films '}];
assert.equal(state.formatBytes(0), '0 B');
assert.equal(state.formatBytes(1536), '1.5 KB');
assert.equal(state.formatSpeed(1024 * 1024), '1.0 MB/s');
assert.equal(state.percent({size_bytes: 200, downloaded_bytes: 50}), 25);
assert.equal(state.statusLabel({status: 'pending'}), '等待中');
assert.equal(state.modeLabel({mode: 'both'}), '历史＋实时');
assert.equal(state.historyLabel({history: 'recent'}), '最近 100 条');
assert.equal(state.subscriptionName({source: '@movies', title: 'Movies', folder: ' Films '}), ' Films ');
assert.equal(state.taskName({id: 1, subscription_id: 7, source: 'other'}), ' Films ');
assert.equal(state.taskName({id: 2, subscription_id: 8, source: 'other'}), 'other');
''')


if __name__ == '__main__':
    unittest.main()

