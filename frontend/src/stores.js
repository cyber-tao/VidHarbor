import { defineStore } from 'pinia'
import { markRaw } from 'vue'
import { api } from './api.js'

const PAGE_SIZE = 50
const sources = {
  tasks: { fetch: params => api.listTasks(params), key: 'tasks' },
  localizationBatches: { fetch: params => api.listLocalizations(params), key: 'batches' },
  uploads: { fetch: params => api.listUploads(params), key: 'uploads' },
}

function isNewerRecord(row, previous) {
  return !!(row?.created_at && previous?.created_at && row.created_at > previous.created_at)
}

function queueState() {
  return { page: 0, total: null, active: 0, loading: false, error: '', removed: {}, sequence: 0 }
}

export const useEvents = defineStore('events', {
  state: () => ({
    connected: false,
    tasks: {},
    logs: [],
    logPaused: false,
    logExpanded: false,
    statsVersion: 0,
    stats: null,
    statsError: '',
    statsSequence: 0,
    latestLocalization: null,
    localizationBatches: {},
    uploads: {},
    queues: Object.fromEntries(Object.keys(sources).map(key => [key, queueState()])),
  }),
  getters: {
    taskList: (s) => Object.values(s.tasks).sort((a, b) => b.id - a.id),
    localizationBatchList: (s) => Object.values(s.localizationBatches).sort(
      (a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')),
    ),
    uploadList: (s) => Object.values(s.uploads).sort((a, b) => b.id - a.id),
    lastLog: (s) => s.logs.at(-1),
    activeCount: (s) => s.stats?.active_counts?.downloads ?? s.queues.tasks.active,
    activeLocalizationCount: (s) => s.stats?.active_counts?.localizations ?? s.queues.localizationBatches.active,
    activeUploadCount: (s) => s.stats?.active_counts?.uploads ?? s.queues.uploads.active,
  },
  actions: {
    connect() {
      if (this._es) return
      const es = markRaw(new EventSource('/api/events'))
      this._es = es
      es.addEventListener('hello', () => {
        this.connected = true
        this.refreshStats()
        for (const queue of Object.keys(sources)) this.refreshQueue(queue)
      })
      es.onerror = () => { this.connected = false }
      for (const [name, kind] of Object.entries({
        task: 'tasks', localization_batch: 'localizationBatches', upload: 'uploads',
      })) {
        es.addEventListener(name, event => this.mergeRows(kind, [JSON.parse(event.data)]))
        es.addEventListener(name + 's', event => this.mergeRows(kind, JSON.parse(event.data)))
      }
      es.addEventListener('log', (e) => {
        this.logs.push(JSON.parse(e.data))
        if (this.logs.length > 800) this.logs.splice(0, this.logs.length - 800)
      })
      es.addEventListener('stats_dirty', () => {
        this.statsVersion++
        this.scheduleStats()
      })
      es.addEventListener('localization', (e) => {
        this.latestLocalization = JSON.parse(e.data)
      })
    },
    disconnect() {
      this._es?.close()
      this._es = null
      this.connected = false
      clearTimeout(this._statsTimer)
    },
    scheduleStats() {
      if (this._statsTimer) return
      this._statsTimer = setTimeout(() => {
        this._statsTimer = null
        this.refreshStats()
      }, 200)
    },
    async refreshStats() {
      const seq = ++this.statsSequence
      try {
        const data = await api.stats()
        if (seq !== this.statsSequence) return
        this.stats = data
        this.statsError = ''
      } catch (e) {
        if (seq === this.statsSequence) this.statsError = e.message
      }
    },
    // Replay contains only recent rows. Only explicit deletion events remove older records.
    mergeRows(kind, rows) {
      const table = this[kind]
      const queue = this.queues[kind]
      for (const row of rows) {
        const prev = table[row.id]
        const removed = queue.removed[row.id]
        if (isNewerRecord(prev, row) || isNewerRecord(removed, row)) continue
        if (row.deleted) {
          if (row.execution_id && prev?.execution_id && prev.execution_id !== row.execution_id
              && row.created_at === prev.created_at) continue
          queue.removed[row.id] = {
            created_at: row.created_at || prev?.created_at || removed?.created_at,
            execution_id: row.execution_id || prev?.execution_id || removed?.execution_id,
          }
          if (prev && queue.total != null) queue.total = Math.max(0, queue.total - 1)
          delete table[row.id]
          continue
        }
        // SQLite may reuse an ID after deletion. A newer creation is a different record.
        if (removed && (kind === 'localizationBatches' || !isNewerRecord(row, removed))) continue
        if (prev && !isNewerRecord(row, prev) && (row.updated_at || '') < (prev.updated_at || '')) continue
        delete queue.removed[row.id]
        table[row.id] = row
      }
    },
    async fetchPage(kind, page) {
      const queue = this.queues[kind]
      const seq = ++queue.sequence
      queue.loading = true
      try {
        const source = sources[kind]
        const data = await source.fetch({ page, page_size: PAGE_SIZE })
        if (seq !== queue.sequence) return
        this.mergeRows(kind, data[source.key])
        queue.page = Math.max(queue.page, page)
        queue.total = data.total
        queue.active = data.active_count ?? queue.active
        queue.error = ''
      } catch (e) {
        if (seq === queue.sequence) queue.error = e.message
      } finally {
        if (seq === queue.sequence) queue.loading = false
      }
    },
    async refreshQueue(kind) {
      const queue = this.queues[kind]
      if (queue.loading) return
      await this.fetchPage(kind, 1)
      if (queue.page > 1 && !queue.loading && !queue.error) await this.fetchPage(kind, queue.page)
    },
    loadMore(kind) {
      const queue = this.queues[kind]
      if (!queue.loading) return this.fetchPage(kind, queue.page + 1)
    },
    removeLocalTask(task) { this.mergeRows('tasks', [{ ...task, deleted: true }]) },
    removeLocalBatch(id) { this.mergeRows('localizationBatches', [{ id, deleted: true }]) },
    removeLocalUpload(task) { this.mergeRows('uploads', [{ ...task, deleted: true }]) },
  },
})
