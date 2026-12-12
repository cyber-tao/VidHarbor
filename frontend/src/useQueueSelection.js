import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useEvents } from './stores.js'
import { api } from './api.js'
import { t } from './i18n.js'

// A link to a specific record always wins over the filtered list and recent SSE replay.
export function useQueueSelection(kind, filtered, onSelect) {
  const route = useRoute()
  const router = useRouter()
  const events = useEvents()
  const uploads = kind === 'uploads'
  const name = uploads ? 'uploads' : 'localizations'
  const param = uploads ? 'taskId' : 'batchId'
  const detailRoute = uploads ? 'upload-detail' : 'localization-detail'
  const selectedId = ref(null)
  const id = computed(() => route.params[param])
  const selected = computed(() => events[kind][selectedId.value] || null)
  const error = ref('')
  const loading = ref(false)
  const queue = events.queues[kind]
  const listEl = ref(null)
  const detailEl = ref(null)
  let seq = 0
  let timer
  let lastScroll = 0

  function select(row, { updateUrl = true } = {}) {
    selectedId.value = row.id
    error.value = ''
    onSelect?.(row)
    if (updateUrl && String(row.id) !== id.value) {
      lastScroll = listEl.value?.scrollTop ?? 0
      const target = { name: detailRoute, params: { [param]: row.id } }
      if (id.value) router.replace(target)
      else router.push(target)
    }
  }

  async function loadSelected() {
    const key = id.value
    const token = ++seq
    if (!key) {
      loading.value = false
      error.value = ''
      if (filtered.value.length && !selected.value) select(filtered.value[0], { updateUrl: false })
      return
    }
    const previous = selected.value
    loading.value = !previous
    try {
      const res = uploads ? await api.getUpload(key) : await api.getLocalizationBatch(key)
      if (token !== seq || key !== id.value) return
      const row = uploads ? res.upload : res.batch
      events.mergeRows(kind, [row])
      error.value = ''
      if (selected.value && loading.value) onSelect?.(selected.value)
    } catch (e) {
      if (token !== seq || key !== id.value) return
      if (selected.value !== previous) return
      if (e.status === 404 && previous) events.mergeRows(kind, [{ ...previous, deleted: true }])
      error.value = e.message
    } finally {
      if (seq === token) loading.value = false
    }
  }
  const detailError = computed(() => id.value && queue.removed[id.value] ? t('common.removed') : error.value)
  watch(id, key => {
    error.value = ''
    selectedId.value = key ? (uploads ? Number(key) : key) : null
    if (selected.value) onSelect?.(selected.value)
    loadSelected()
    nextTick(() => {
      if (key) detailEl.value?.focus({ preventScroll: true })
      else if (listEl.value) listEl.value.scrollTop = lastScroll
    })
  }, { immediate: true })
  watch(filtered, list => {
    if (!id.value && list.length && !list.some(row => row.id === selectedId.value)) select(list[0], { updateUrl: false })
    if (!id.value && !list.length) selectedId.value = null
  })
  watch(() => events.connected, connected => { if (connected) loadSelected() })
  onMounted(() => {
    events.refreshQueue(kind)
    timer = window.setInterval(() => {
      if (!events.connected && !document.hidden) {
        events.refreshQueue(kind)
        loadSelected()
      }
    }, 4000)
  })
  onUnmounted(() => { ++seq; clearInterval(timer) })

  return {
    selected, selectedId, select, loading, detailError, loadSelected, listEl, detailEl,
    showDetail: computed(() => !!id.value),
    backToList: () => router.replace({ name }),
  }
}
