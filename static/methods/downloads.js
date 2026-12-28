// 本地下载订阅、任务记录和运行参数的页面操作。
(() => {
  const api = window.TgcsApi;
  function normalizeSubscriptionPayload(form) {
    const mediaTypes = Array.isArray(form.media_types) ? form.media_types.filter(Boolean) : [];
    const extensions = value => String(value || "").split(/[\r\n,;，；]+/).map(item => item.replace(/^[.*]+|[.*]+$/g, "").trim().replace(/^\./, "").toLowerCase()).filter(Boolean);
    return {
      source: String(form.source || "").trim(),
      source_type: ["channel", "saved", "private"].includes(form.source_type) ? form.source_type : "channel",
      folder: String(form.folder || "").trim(),
      mode: ["both", "history", "realtime"].includes(form.mode) ? form.mode : "both",
      history: ["recent", "all", "range"].includes(form.history) ? form.history : "recent",
      start_id: Number(form.start_id || 0) || 0,
      end_id: Number(form.end_id || 0) || 0,
      media_types: mediaTypes,
      include_extensions: extensions(form.include_extensions),
      exclude_extensions: extensions(form.exclude_extensions),
      min_bytes: Math.max(0, Number(form.min_bytes || 0) || 0),
      max_bytes: Math.max(0, Number(form.max_bytes || 0) || 0),
      save_caption: Boolean(form.save_caption)
    };
  }

  const downloadsMethods = {
    async loadDownloads() {
      const request = this.downloadsRequest = (this.downloadsRequest || 0) + 1;
      const result = api.ensureSuccess(await api.getJson("/api/downloads", {cache: "no-store"}), "加载本地下载失败");
      if (request !== this.downloadsRequest) return;
      this.downloads = result;
      this.downloadServerSettings = {...result.settings};
      if (!this.downloadsSettingsDirty) this.downloadsSettings = {...result.settings};
    },
    isDownloadsPanelVisible() {
      if (this.currentView !== "home" || this.setupStatus?.needs_setup) return false;
      return this.isSinglePage || this.workspaceSection === "downloads";
    },
    syncDownloadsPolling() {
      if (this.isDownloadsPanelVisible()) this.startDownloadsPolling();
      else this.stopDownloadsPolling();
    },
    startDownloadsPolling() {
      if (typeof setTimeout !== "function" || typeof clearTimeout !== "function" || !this.isDownloadsPanelVisible()) {
        this.stopDownloadsPolling();
        return;
      }
      if (this.downloadsPollingActive) return;
      this.downloadsPollingActive = true;
      const tick = async () => {
        if (!this.downloadsPollingActive || !this.isDownloadsPanelVisible()) {
          this.stopDownloadsPolling();
          return;
        }
        await Promise.all([
          this.loadDownloads().catch(() => {}),
          this.loadDownloadTasks().catch(() => {})
        ]);
        if (!this.downloadsPollingActive || !this.isDownloadsPanelVisible()) {
          this.stopDownloadsPolling();
          return;
        }
        const hasActive = Number(this.downloads?.stats?.downloading || 0) > 0;
        this.downloadsTimer = setTimeout(tick, hasActive ? 1500 : 5000);
      };
      tick();
    },
    stopDownloadsPolling() {
      this.downloadsPollingActive = false;
      if (this.downloadsTimer) {
        clearTimeout(this.downloadsTimer);
        this.downloadsTimer = null;
      }
    },
    async refreshDownloads() {
      await this.loadDownloads();
      await this.loadDownloadTasks();
    },
    resetDownloadsForAccountSwitch() {
      this.stopDownloadsPolling();
      this.downloadsRequest++;
      this.downloadsTasksRequest++;
      this.downloads = {
        authorized: false,
        subscriptions: [],
        stats: {downloading: 0, pending: 0, done: 0, failed: 0, total_bytes: 0, free_bytes: 0},
        active: [],
        settings: {concurrency: 2, retries: 3, min_free_gb: 50, poll_seconds: 30},
        warning: ""
      };
      this.downloadItems = [];
      this.downloadTotal = 0;
      this.downloadPage = 1;
      this.downloadJumpPage = "1";
      this.downloadQuery = "";
      this.downloadDateFrom = "";
      this.downloadDateTo = "";
      this.downloadSearchDraft = "";
      this.downloadDateFromDraft = "";
      this.downloadDateToDraft = "";
      this.downloadHighlightId = null;
      this.downloadsView = "queue";
      this.downloadsSettingsDirty = false;
    },
    toggleDownloadAdd() {
      if (this.downloadSaving) return;
      this.addingDownload = !this.addingDownload;
      this.editingDownload = null;
      if (this.addingDownload) this.resetDownloadForm();
    },
    resetDownloadForm() {
      Object.assign(this.downloadForm, {
        source: "",
        source_type: "channel",
        folder: "",
        mode: "both",
        history: "recent",
        start_id: "",
        end_id: "",
        media_types: ["video", "document"],
        include_extensions: "",
        exclude_extensions: "",
        min_bytes: "",
        max_bytes: "",
        save_caption: true
      });
    },
    editDownload(item) {
      if (this.downloadSaving) return;
      this.editingDownload = item;
      this.addingDownload = false;
      Object.assign(this.downloadForm, {
        source: String(item.source || ""),
        source_type: item.source_type || "channel",
        folder: String(item.folder || ""),
        mode: item.mode || "both",
        history: item.history || "recent",
        start_id: item.start_id || "",
        end_id: item.end_id || "",
        media_types: [...(item.media_types || [])],
        include_extensions: (item.include_extensions || []).join(","),
        exclude_extensions: (item.exclude_extensions || []).join(","),
        min_bytes: item.min_bytes || "",
        max_bytes: item.max_bytes || "",
        save_caption: Boolean(item.save_caption)
      });
      if (typeof document !== "undefined") {
        this.$nextTick(() => document.getElementById("download-add-form")?.scrollIntoView({block: "nearest"}));
      }
    },
    cancelDownloadEdit() {
      this.addingDownload = false;
      this.editingDownload = null;
      this.resetDownloadForm();
    },
    async saveDownload() {
      if (this.downloadSaving) return;
      const payload = normalizeSubscriptionPayload(this.downloadForm);
      if (this.editingDownload) {
        payload.source = this.editingDownload.source_type === "saved" ? "saved" : String(this.editingDownload.source || payload.source).trim();
        payload.source_type = ["channel", "saved", "private"].includes(this.editingDownload.source_type) ? this.editingDownload.source_type : "channel";
      }
      if (payload.source_type === "saved") payload.source = "";
      if (payload.source_type !== "saved" && !payload.source) {
        this.showToast(payload.source_type === "private" ? "请填写私聊对象的用户 ID、@用户名或 t.me 链接" : "请填写频道或私聊的 ID、@用户名或 t.me 链接", "error");
        return;
      }
      if (!payload.media_types.length) {
        this.showToast("请至少选择一种媒体类型", "error");
        return;
      }
      if (payload.history === "range" && payload.end_id && payload.start_id > payload.end_id) {
        this.showToast("起始消息 ID 不能大于结束消息 ID", "error");
        return;
      }
      if (payload.max_bytes && payload.min_bytes > payload.max_bytes) {
        this.showToast("最大文件大小不能小于最小文件大小", "error");
        return;
      }
      this.downloadSaving = true;
      try {
        const request = this.editingDownload
          ? api.requestJson("/api/downloads/subscriptions/" + this.editingDownload.id, {method: "PUT", json: payload})
          : api.postJson("/api/downloads/subscriptions", payload);
        const result = api.ensureSuccess(await request, "保存下载订阅失败");
        this.showToast(result.message || "下载订阅已保存");
        this.cancelDownloadEdit();
        await this.refreshDownloads();
      } catch (error) {
        this.handleApiError(error, "保存下载订阅失败");
      } finally {
        this.downloadSaving = false;
      }
    },
    async changeDownload(item, action, fallback) {
      const key = action + ":" + item.id;
      if (this.downloadAction === key) return;
      this.downloadAction = key;
      try {
        const result = api.ensureSuccess(await api.postJson("/api/downloads/subscriptions/" + item.id + "/" + action, {}), fallback);
        if (result.message) this.showToast(result.message);
        await this.refreshDownloads();
      } catch (error) {
        this.handleApiError(error, fallback);
      } finally {
        this.downloadAction = "";
      }
    },
    pauseDownload(item) {
      return this.changeDownload(item, "pause", "暂停下载失败");
    },
    resumeDownload(item) {
      return this.changeDownload(item, "resume", "恢复下载失败");
    },
    async deleteDownload(item) {
      if (!window.confirm(this.$t("删除这个本地下载订阅吗？已下载文件和记录会保留。"))) return;
      try {
        const result = api.ensureSuccess(await api.deleteJson("/api/downloads/subscriptions/" + item.id), "删除下载订阅失败");
        if (this.editingDownload?.id === item.id) this.cancelDownloadEdit();
        if (result.message) this.showToast(result.message);
        await this.refreshDownloads();
      } catch (error) {
        this.handleApiError(error, "删除下载订阅失败");
      }
    },
    async retryDownload(item) {
      return this.retryDownloadTask(item, "retry", "重新排队失败");
    },
    async redownloadDownload(item) {
      return this.retryDownloadTask(item, "redownload", "重新下载失败");
    },
    async retryDownloadTask(item, action, fallback) {
      const key = action + ":" + item.id;
      if (this.downloadAction === key) return;
      this.downloadAction = key;
      try {
        const result = api.ensureSuccess(await api.postJson("/api/downloads/tasks/" + item.id + "/" + action, {}), fallback);
        if (result.message) this.showToast(result.message);
        await this.refreshDownloads();
      } catch (error) {
        this.handleApiError(error, fallback);
      } finally {
        this.downloadAction = "";
      }
    },
    async selectDownloadView(view) {
      if (arguments.length > 1) {
        this.downloadPage = Math.max(1, Number(arguments[1] || 1));
      } else {
        if (this.downloadsView === view) return;
        this.downloadsView = view;
        this.downloadPage = 1;
        this.downloadHighlightId = null;
      }
      this.downloadJumpPage = String(this.downloadPage);
      await this.loadDownloadTasks();
    },
    async loadDownloadTasks(page) {
      const requested = Math.max(1, Number(page || this.downloadPage || 1));
      const request = this.downloadsTasksRequest = (this.downloadsTasksRequest || 0) + 1;
      this.downloadPage = requested;
      const params = new URLSearchParams({view: this.downloadsView, page: String(requested), limit: "30"});
      if (this.downloadQuery) params.set("q", this.downloadQuery);
      if (this.downloadDateFrom) params.set("date_from", this.downloadDateFrom);
      if (this.downloadDateTo) params.set("date_to", this.downloadDateTo);
      this.downloadLoading = true;
      try {
        const result = api.ensureSuccess(await api.getJson("/api/downloads/tasks?" + params.toString(), {cache: "no-store"}), "加载下载任务失败");
        if (request !== this.downloadsTasksRequest) return;
        const totalPages = Math.max(1, Math.ceil(Number(result.total || 0) / 30));
        if (requested > totalPages) {
          await this.loadDownloadTasks(totalPages);
          return;
        }
        this.downloadItems = result.items || [];
        this.downloadTotal = result.total || 0;
        if (arguments.length >= 1) this.downloadJumpPage = String(this.downloadPage);
      } catch (error) {
        if (request === this.downloadsTasksRequest) this.handleApiError(error, "加载下载任务失败");
      } finally {
        if (request === this.downloadsTasksRequest) this.downloadLoading = false;
      }
    },
    async applyDownloadSearch() {
      this.downloadQuery = String(this.downloadSearchDraft || "").trim();
      this.downloadDateFrom = String(this.downloadDateFromDraft || "").trim();
      this.downloadDateTo = String(this.downloadDateToDraft || "").trim();
      if (this.downloadDateFrom && this.downloadDateTo && this.downloadDateFrom > this.downloadDateTo) {
        this.showToast("开始日期不能晚于结束日期", "error");
        return;
      }
      this.downloadPage = 1;
      this.downloadJumpPage = "1";
      this.downloadHighlightId = null;
      await this.loadDownloadTasks(1);
    },
    async resetDownloadSearch() {
      this.downloadSearchDraft = "";
      this.downloadDateFromDraft = "";
      this.downloadDateToDraft = "";
      this.downloadQuery = "";
      this.downloadDateFrom = "";
      this.downloadDateTo = "";
      this.downloadHighlightId = null;
      await this.loadDownloadTasks(1);
    },
    async jumpDownloadPage() {
      const raw = String(this.downloadJumpPage ?? "").trim();
      const target = Number(raw);
      const totalPages = Math.max(1, Math.ceil((this.downloadTotal || 0) / 30));
      if (!raw || !Number.isInteger(target) || target < 1 || target > totalPages) {
        this.showToast(`请输入 1 到 ${totalPages} 之间的页码`, "error");
        this.downloadJumpPage = String(this.downloadPage);
        return;
      }
      await this.loadDownloadTasks(target);
    },
    async focusDownloadRecord() {
      const query = String(this.downloadSearchDraft || "").trim();
      const dateFrom = String(this.downloadDateFromDraft || "").trim();
      const dateTo = String(this.downloadDateToDraft || "").trim();
      if (!query && !dateFrom && !dateTo) {
        this.showToast("请先输入文件名、标签或时间范围", "error");
        return;
      }
      if (dateFrom && dateTo && dateFrom > dateTo) {
        this.showToast("开始日期不能晚于结束日期", "error");
        return;
      }
      this.downloadQuery = query;
      this.downloadDateFrom = dateFrom;
      this.downloadDateTo = dateTo;
      const firstParams = new URLSearchParams({
        view: this.downloadsView, page: "1", limit: "1",
      });
      if (query) firstParams.set("q", query);
      if (dateFrom) firstParams.set("date_from", dateFrom);
      if (dateTo) firstParams.set("date_to", dateTo);
      try {
        const first = api.ensureSuccess(await api.getJson("/api/downloads/tasks?" + firstParams.toString(), {cache: "no-store"}), "查找记录失败");
        if (!first.items || !first.items.length) {
          this.showToast("没有匹配的记录");
          return;
        }
        const targetId = first.items[0].id;
        const params = new URLSearchParams({
          view: this.downloadsView, page: "1", limit: "30", focus_id: String(targetId),
        });
        if (query) params.set("q", query);
        if (dateFrom) params.set("date_from", dateFrom);
        if (dateTo) params.set("date_to", dateTo);
        const result = api.ensureSuccess(await api.getJson("/api/downloads/tasks?" + params.toString(), {cache: "no-store"}), "定位记录失败");
        this.downloadItems = result.items || [];
        this.downloadTotal = result.total || 0;
        this.downloadPage = result.focus_page || 1;
        this.downloadJumpPage = String(this.downloadPage);
        this.downloadHighlightId = targetId;
        if (typeof document !== "undefined") {
          this.$nextTick(() => {
            document.getElementById("download-task-row-" + targetId)?.scrollIntoView({block: "center", behavior: "smooth"});
          });
        }
      } catch (error) {
        this.handleApiError(error, "定位记录失败");
      }
    },
    async saveDownloadSettings() {
      if (this.downloadSaving) return;
      const submitted = {...this.downloadsSettings};
      this.downloadsSettingsDirty = true;
      this.downloadSaving = true;
      try {
        const payload = {
          concurrency: Number(submitted.concurrency),
          retries: Number(submitted.retries),
          min_free_gb: Number(submitted.min_free_gb),
          poll_seconds: Number(submitted.poll_seconds)
        };
        const result = api.ensureSuccess(await api.requestJson("/api/downloads/settings", {method: "PUT", json: payload}), "保存下载设置失败");
        this.downloadsSettingsDirty = false;
        this.showToast(result.message || "下载设置已保存");
        await this.loadDownloads();
        this.syncDownloadsPolling();
      } catch (error) {
        this.handleApiError(error, "保存下载设置失败");
      } finally {
        this.downloadSaving = false;
      }
    }
  };

  (window.TgcsMethodGroups ||= {}).downloadsMethods = downloadsMethods;
})();
