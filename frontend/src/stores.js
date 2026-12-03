import { defineStore } from 'pinia'

import { api } from './api.js'

/** SSE 实时事件：任务进度 / 日志 / 统计刷新信号 */
export const useEvents = defineStore('events', {
  state: () => ({
    connected: false,
    tasks: {},            // id -> task snapshot
    logs: [],             // {level,name,message,ts}
    logPaused: false,
    logExpanded: false,
    statsVersion: 0,      // 收到 stats_dirty 时自增，视图 watch 触发刷新
    latestLocalization: null,
    localizationBatches: {}, // batchId -> batch snapshot
  }),
  getters: {
    taskList: (s) => Object.values(s.tasks).sort((a, b) => b.id - a.id),
    localizationBatchList: (s) => Object.values(s.localizationBatches).sort(
      (a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')),
    ),
    lastLog: (s) => (s.logs.length ? s.logs[s.logs.length - 1] : null),
    activeCount: (s) => Object.values(s.tasks).filter(
      (t) => t.status === 'pending' || t.status === 'running',
    ).length,
    activeLocalizationCount: (s) => Object.values(s.localizationBatches).filter(
      (b) => b.status === 'pending' || b.status === 'running',
    ).length,
  },
  actions: {
    connect() {
      if (this._es) return
      const es = new EventSource('/api/events')
      this._es = es
      es.addEventListener('hello', () => { this.connected = true })
      es.onerror = () => { this.connected = false }
      es.addEventListener('task', (e) => {
        const t = JSON.parse(e.data)
        this.tasks[t.id] ? Object.assign(this.tasks[t.id], t) : (this.tasks[t.id] = t)
      })
      es.addEventListener('tasks', (e) => {
        const list = JSON.parse(e.data)
        this.tasks = {}
        for (const t of list) this.tasks[t.id] = t
      })
      es.addEventListener('log', (e) => {
        if (this.logs.length > 800) this.logs.splice(0, this.logs.length - 800)
        this.logs.push(JSON.parse(e.data))
      })
      es.addEventListener('stats_dirty', () => { this.statsVersion++ })
      es.addEventListener('localization', (e) => {
        this.latestLocalization = JSON.parse(e.data)
      })
      es.addEventListener('localization_batches', (e) => {
        const list = JSON.parse(e.data)
        const next = {}
        for (const b of list) next[b.id] = b
        this.localizationBatches = next
      })
      es.addEventListener('localization_batch', (e) => {
        const b = JSON.parse(e.data)
        if (b.deleted) {
          delete this.localizationBatches[b.id]
          return
        }
        const prev = this.localizationBatches[b.id]
        if (!prev || String(b.updated_at || '') >= String(prev.updated_at || '')) {
          this.localizationBatches[b.id] = b
        }
      })
    },
    async loadTasks() {
      try {
        const res = await api.listTasks()
        const next = {}
        for (const t of res.tasks) next[t.id] = t
        this.tasks = next
      } catch { /* SSE 会兜底 */ }
    },
    async loadLocalizations(params = { page_size: 50 }) {
      try {
        const res = await api.listLocalizations(params)
        const next = {}
        for (const b of (res.batches || [])) next[b.id] = b
        this.localizationBatches = next
      } catch { /* SSE 会兜底 */ }
    },
    removeLocalTask(id) { delete this.tasks[id] },
    removeLocalBatch(id) { delete this.localizationBatches[id] },
  },
})
