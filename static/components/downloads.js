// 本地下载工作区：订阅、队列、记录、失败任务与运行参数。
(() => {
  const {AppCard, FieldGroup, EmptyState} = window.TgcsUi;
  const typeLabels = {photo: '图片', video: '视频', audio: '音频', document: '文档', animation: '动图', voice: '语音', sticker: '贴纸'};
  const DownloadsPanel = {
    props:['downloads','form','editing','adding','saving','view','items','total','loading','settings','downloadPage','jumpPage','searchDraft','dateFromDraft','dateToDraft','highlightId'],
    emits:['add','save','cancel','edit','pause','resume','delete','retry','redownload','select-view','save-settings','settings-dirty','open-settings','apply-search','reset-search','jump-page','focus-record','update:jump-page','update:search-draft','update:date-from-draft','update:date-to-draft'],
    components:{AppCard, FieldGroup, EmptyState, ChatEndpoint:window.TgcsUi.ChatEndpoint},
    data(){ return {typeLabels, views:[['queue','下载队列'],['records','已完成'],['failed','失败任务']], modes:[['both','历史＋实时'],['history','历史下载'],['realtime','实时下载']], historyModes:[['recent','最近 100 条'],['all','全部历史'],['range','指定范围']]}; },
    computed:{
      authorizationReady(){ return this.downloads.authorized; },
      subscriptions(){ return this.downloads.subscriptions || []; },
      activeTasks(){ return this.downloads.active || []; },
      totalDownloadSpeed(){ return this.activeTasks.reduce((total, item) => total + Math.max(0, Number(item.speed_bps) || 0), 0); },
      stats(){ return this.downloads.stats || {}; },
      warning(){ return this.downloads.warning || ''; },
      preparationStatus(){ return this.downloads.preparation_status || (this.downloads.indexing ? '正在建立历史索引，完成后按消息时间顺序下载。' : ''); },
      totalPages(){ return Math.max(1, Math.ceil((this.total || 0) / 30)); },
      page(){ return Number(this.downloadPage || 1); }
    },
    methods:{
      formatBytes(value){ const size=Number(value||0); if(size<=0) return '0 B'; const units=['B','KB','MB','GB','TB','PB']; let index=0,number=size; while(number>=1024 && index<units.length-1){number/=1024;index++;} return number.toFixed(number>=10||index===0?0:1)+' '+units[index]; },
      formatSpeed(value){ const speed=Number(value||0); if(speed<=0) return '—'; return this.formatBytes(speed)+'/s'; },
      percent(item){ const total=Number(item.size_bytes||0); if(total<=0) return 0; return Math.min(100, Math.max(0, Number(item.downloaded_bytes||0)/total*100)); },
      statusLabel(item){ return {pending:'等待中',downloading:'下载中',done:'已完成',failed:'失败'}[item.status] || item.status; },
      modeLabel(item){ return {both:'历史＋实时',history:'历史下载',realtime:'实时下载'}[item.mode] || item.mode; },
      historyLabel(item){ return {recent:'最近 100 条',all:'全部历史',range:'指定范围'}[item.history] || item.history; },
      sourceTypeLabel(item){ return {channel:'频道',saved:'收藏夹',private:'私聊'}[item.source_type] || '频道'; },
      sourceDisplay(item){ return item.source_type === 'saved' ? '收藏夹' : (item.source || item.title); },
      mediaLabel(item){ return (item.media_types||[]).map(key=>this.$t(this.typeLabels[key]||key)).join(' / '); },
      extensionList(item){ return [...(item.include_extensions||[]),...(item.exclude_extensions||[])].join(', '); },
      subscriptionName(item){ return item.folder || item.title || item.source; },
      taskSubscription(item){ return this.subscriptions.find(sub=>sub.id===item.subscription_id) || {folder:item.subscription_folder,title:item.subscription_title,source:item.source}; },
      taskName(item){ return this.taskSubscription(item).folder || this.taskSubscription(item).title || item.source || '—'; },
      taskProgress(item){ return item.status === 'done' ? '100%' : item.size_bytes ? this.percent(item).toFixed(0) + '%' : '—'; },
      taskSpeed(item){ return item.status === 'downloading' && Number(item.speed_bps || 0) > 0 ? this.formatSpeed(item.speed_bps) : ''; },
      showSourceSubtitle(item){ return this.sourceDisplay(item) !== this.subscriptionName(item); }
    },
    template: `<app-card>
      <div class="panel-heading"><div class="heading-with-help"><h2 class="panel-title">{{ $t('本地下载') }}</h2></div><div class="workspace-heading-actions"><span class="field-badge field-badge-muted">{{ $t('{count} 个订阅', {count: subscriptions.length}) }}</span><button type="button" class="mapping-add-toggle" :class="adding || editing ? 'btn-secondary' : 'btn-primary'" :disabled="saving" :aria-expanded="adding" aria-controls="download-add-form" @click="$emit('add')">{{ $t(adding ? '取消添加' : '添加来源') }}</button></div></div>
      <p v-if="!authorizationReady" class="inline-warning">{{ $t('本地下载需要先在设置中填写 API ID、API Hash，并登录 Telegram 个人账号。') }}<button type="button" class="text-action" @click="$emit('open-settings')">{{ $t('前往设置登录') }}</button></p>
      <p v-else-if="warning" class="inline-warning">{{ $tm(warning) }}</p>
      <p v-if="preparationStatus" class="inline-warning">{{ $tm(preparationStatus) }}</p>
      <fieldset v-show="adding || editing" id="download-add-form" class="mapping-form" :disabled="saving" :aria-busy="saving">
        <div class="form-row"><chat-endpoint label="来源" v-model:kind="form.source_type" v-model="form.source" :disabled="!!editing"></chat-endpoint><field-group label="保存目录" hint="留空使用来源名称"><input v-model="form.folder" type="text" maxlength="100" class="input-box"></field-group></div>
        <div class="form-row"><field-group label="下载模式"><select v-model="form.mode" class="input-box"><option v-for="[value,label] in modes" :key="value" :value="value">{{ $t(label) }}</option></select></field-group><field-group label="历史范围"><select v-model="form.history" class="input-box"><option v-for="[value,label] in historyModes" :key="value" :value="value">{{ $t(label) }}</option></select></field-group></div>
        <div v-if="form.history === 'range'" class="form-row"><field-group label="起始消息 ID"><input v-model="form.start_id" type="number" min="0" class="input-box"></field-group><field-group label="结束消息 ID"><input v-model="form.end_id" type="number" min="0" class="input-box"></field-group></div>
        <fieldset class="form-surface"><legend class="field-label">{{ $t('媒体类型') }}</legend><div class="download-type-grid"><label v-for="(label,key) in typeLabels" :key="key" class="choice-card"><input v-model="form.media_types" type="checkbox" :value="key"><span class="choice-title">{{ $t(label) }}</span></label></div></fieldset>
        <div class="form-row"><field-group label="扩展名白名单" hint="逗号分隔，例如 mp4, mkv, zip"><input v-model="form.include_extensions" type="text" class="input-box font-mono text-sm"></field-group><field-group label="扩展名黑名单" hint="逗号分隔"><input v-model="form.exclude_extensions" type="text" class="input-box font-mono text-sm"></field-group></div>
        <div class="form-row"><field-group label="最小大小（字节）"><input v-model="form.min_bytes" type="number" min="0" class="input-box"></field-group><field-group label="最大大小（字节）"><input v-model="form.max_bytes" type="number" min="0" class="input-box"></field-group></div>
        <label class="choice-card"><input type="checkbox" v-model="form.save_caption"><span class="choice-copy-inline"><span class="choice-title">{{ $t('保存消息说明') }}</span><span class="choice-description">{{ $t('有正文时生成同名 .txt 文件') }}</span></span></label>
        <div class="rule-form-actions"><button type="button" class="btn-primary" :disabled="saving" @click="$emit('save')">{{ $t(saving ? '保存中…' : (editing ? '保存修改' : '添加订阅')) }}</button><button type="button" class="btn-secondary" :disabled="saving" @click="$emit('cancel')">{{ $t('取消') }}</button></div>
      </fieldset>
      <div class="download-stats-grid" role="group" :aria-label="$t('下载统计')">
        <div class="status-card status-tone-info"><div class="status-label">{{ $t('总下载速度') }}</div><div class="status-value">{{ formatBytes(totalDownloadSpeed) }}/s</div></div>
        <div class="status-card status-tone-info"><div class="status-label">{{ $t('下载中') }}</div><div class="status-value">{{ stats.downloading || 0 }}</div></div>
        <div class="status-card status-tone-warning"><div class="status-label">{{ $t('等待中') }}</div><div class="status-value">{{ stats.pending || 0 }}</div></div>
        <div class="status-card status-tone-positive"><div class="status-label">{{ $t('已完成') }}</div><div class="status-value">{{ stats.done || 0 }}</div></div>
        <div class="status-card status-tone-negative"><div class="status-label">{{ $t('失败') }}</div><div class="status-value">{{ stats.failed || 0 }}</div></div>
        <div class="status-card status-tone-neutral"><div class="status-label">{{ $t('已下载') }}</div><div class="status-value">{{ formatBytes(stats.total_bytes) }}</div></div>
        <div class="status-card status-tone-neutral"><div class="status-label">{{ $t('剩余空间') }}</div><div class="status-value">{{ formatBytes(stats.free_bytes) }}</div></div>
      </div>
      <div v-if="activeTasks.length" class="download-active-list"><article v-for="item in activeTasks" :key="item.id" class="mapping-entry"><div class="download-progress-heading"><strong>{{ item.file_name }}</strong><span>{{ percent(item).toFixed(0) }}%</span></div><div class="sync-progress-track"><div class="sync-progress-value" :style="{width: percent(item)+'%'}"></div></div><p class="download-progress-meta">{{ formatBytes(item.downloaded_bytes) }} / {{ formatBytes(item.size_bytes) }} · {{ formatSpeed(item.speed_bps) }}</p></article></div>
      <div class="download-table-tabs" role="tablist" :aria-label="$t('下载任务视图')"><button v-for="[value,label] in views" :key="value" type="button" class="mode-button" :class="{'mode-button-active': view===value}" @click="$emit('select-view', value)">{{ $t(label) }}</button></div>
      <div class="download-filter-bar">
        <input type="text" maxlength="100" class="input-box" :placeholder="$t('文件名 / 标签关键字')" :aria-label="$t('文件名 / 标签关键字')" :value="searchDraft" @input="$emit('update:search-draft', $event.target.value)" @keyup.enter="$emit('apply-search')">
        <label class="download-progress-meta">{{ $t('开始日期') }} <input type="date" class="input-box" :value="dateFromDraft" @change="$emit('update:date-from-draft', $event.target.value)" @keyup.enter="$emit('apply-search')"></label>
        <label class="download-progress-meta">{{ $t('结束日期') }} <input type="date" class="input-box" :value="dateToDraft" @change="$emit('update:date-to-draft', $event.target.value)" @keyup.enter="$emit('apply-search')"></label>
        <button type="button" class="btn-primary" :disabled="loading" @click="$emit('apply-search')">{{ $t('搜索') }}</button>
        <button type="button" class="btn-secondary" :disabled="loading" @click="$emit('focus-record')">{{ $t('定位并高亮') }}</button>
        <button type="button" class="btn-secondary" :disabled="loading" @click="$emit('reset-search')">{{ $t('重置') }}</button>
      </div>
      <div class="mapping-scroll"><table class="download-table"><thead><tr><th>{{ $t('来源') }}</th><th>{{ $t('文件') }}</th><th>{{ $t('状态') }}</th><th>{{ $t('进度') }}</th><th>{{ $t('时间') }}</th><th class="download-actions-column">{{ $t('操作') }}</th></tr></thead><tbody><template v-for="item in items" :key="item.id"><tr :id="'download-task-row-' + item.id" :class="{'download-highlight-row': highlightId === item.id}"><td>{{ taskName(item) }}</td><td class="download-file-cell"><strong>{{ item.file_name }}</strong><small :title="item.file_path">{{ item.file_path }}</small></td><td><span class="field-badge" :class="{'field-badge-muted':item.status==='pending'}">{{ $t(statusLabel(item)) }}</span></td><td><div>{{ taskProgress(item) }}</div><small v-if="taskSpeed(item)" class="download-progress-meta">{{ taskSpeed(item) }}</small></td><td>{{ item.published_time || item.published_at || '—' }}</td><td class="download-actions-column"><button v-if="item.status==='failed' && !item.deleted" type="button" class="btn-secondary" @click="$emit('retry', item)">{{ $t('重试') }}</button><button v-if="['done','failed'].includes(item.status) && !item.deleted" type="button" class="btn-secondary" @click="$emit('redownload', item)">{{ $t('重新下载') }}</button></td></tr><tr v-if="item.error" class="download-error-row"><td colspan="6" class="download-error">{{ $tm(item.error) }}</td></tr></template></tbody></table><empty-state v-if="!items.length" text="暂无下载任务"></empty-state></div>
      <div class="download-pagination"><button type="button" class="btn-secondary" :disabled="page<=1 || loading" @click="$emit('select-view', view, page-1)">{{ $t('上一页') }}</button><span>{{ page }} / {{ totalPages }}</span><button type="button" class="btn-secondary" :disabled="page>=totalPages || loading" @click="$emit('select-view', view, page+1)">{{ $t('下一页') }}</button><label class="download-progress-meta">{{ $t('跳至') }} <input type="number" min="1" :max="totalPages" class="input-box download-jump-input" :value="jumpPage" @input="$emit('update:jump-page', $event.target.value)" @keyup.enter="$emit('jump-page')"></label><button type="button" class="btn-secondary" :disabled="loading" @click="$emit('jump-page')">{{ $t('跳转') }}</button></div>
      <div class="mapping-scroll mt-4 space-y-2"><article v-for="item in subscriptions" :key="item.id" class="mapping-entry" :class="{'mapping-paused': !item.enabled}"><div class="download-subscription-heading"><div><strong>{{ subscriptionName(item) }}</strong> <span class="field-badge field-badge-muted">{{ $t(sourceTypeLabel(item)) }}</span><small v-if="showSourceSubtitle(item)" :title="sourceDisplay(item)">{{ $t(sourceDisplay(item)) }}</small></div><div class="mapping-meta"><span>{{ $t(modeLabel(item)) }}</span><span>{{ $t(historyLabel(item)) }}</span><span>{{ $t(item.enabled ? '已启用' : '已暂停') }}</span></div></div><div class="download-subscription-meta"><span>{{ mediaLabel(item) }}</span><span v-if="extensionList(item)">{{ extensionList(item) }}</span><span><template v-if="item.downloading">{{ $t('下载中 {count}', {count:item.downloading}) }} · </template>{{ $t('待处理 {count}', {count:item.pending||0}) }} · {{ $t('已完成 {count}', {count:item.done||0}) }} · {{ $t('失败 {count}', {count:item.failed||0}) }}</span></div><p v-if="item.error" class="download-error">{{ $tm(item.error) }}</p><div class="inline-actions"><button :disabled="saving" @click="$emit('edit', item)">{{ $t('编辑') }}</button><button :disabled="saving" @click="$emit(item.enabled ? 'pause' : 'resume', item)">{{ $t(item.enabled ? '暂停' : '恢复') }}</button><button @click="$emit('delete', item)" class="danger-text">{{ $t('删除') }}</button></div></article><empty-state v-if="!subscriptions.length" text="添加来源后，程序会把符合条件的媒体自动保存到 download 目录。"></empty-state></div>
      <details class="compact-details mt-4"><summary>{{ $t('下载设置') }}</summary><fieldset class="form-surface" :disabled="saving"><div class="form-row"><field-group label="同时下载文件数"><input v-model="settings.concurrency" @input="$emit('settings-dirty')" type="number" min="1" max="8" class="input-box"></field-group><field-group label="失败自动重试"><input v-model="settings.retries" @input="$emit('settings-dirty')" type="number" min="0" max="10" class="input-box"></field-group></div><div class="form-row"><field-group label="磁盘剩余保护（GB）"><input v-model="settings.min_free_gb" @input="$emit('settings-dirty')" type="number" min="0" class="input-box"></field-group><field-group label="新增检查间隔（秒）"><input v-model="settings.poll_seconds" @input="$emit('settings-dirty')" type="number" min="5" max="3600" class="input-box"></field-group></div><button type="button" class="btn-primary" :disabled="saving" @click="$emit('save-settings', settings)">{{ $t('保存设置') }}</button></fieldset></details>
    </app-card>`
  };
  Object.assign(window.TgcsComponents ||= {}, {DownloadsPanel});
})();
