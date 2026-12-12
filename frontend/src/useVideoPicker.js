import { computed, ref, watch } from 'vue'
import { api } from './api.js'

const PAGE_SIZE = 30

export function useVideoPicker(props, onSelect, isBusy = () => false) {
  const videos = ref([])
  const videoQuery = ref('')
  const selectedVideo = ref(null)
  const selectedVideoId = computed({
    get: () => selectedVideo.value?.id ?? null,
    set: id => {
      const row = videos.value.find(v => v.id === id)
      if (row) choose(row)
    },
  })
  const page = ref(1)
  const total = ref(0)
  const loadingVideos = ref(false)
  const videoError = ref('')
  const hasMore = computed(() => page.value * PAGE_SIZE < total.value)
  let request = 0
  let sourceRequest = 0
  function choose(row) {
    selectedVideo.value = row
    const seq = ++sourceRequest
    onSelect(row.id, () => seq === sourceRequest && props.open)
  }
  async function search(nextPage, initial = false) {
    const seq = ++request
    const q = videoQuery.value.trim()
    loadingVideos.value = true
    videoError.value = ''
    try {
      const res = await api.videos({ page: nextPage, page_size: PAGE_SIZE, q })
      if (seq !== request) return
      const rows = res.items
      const id = initial ? Number(props.initialVideoId) : /^\d+$/.test(q) ? Number(q) : 0
      if (id && nextPage === 1 && !rows.some(row => row.id === id)) {
        try {
          rows.unshift(await api.video(id))
        } catch (e) {
          if (initial || e.status !== 404) throw e
        }
      }
      if (seq !== request) return
      page.value = nextPage
      total.value = res.total
      videos.value = rows
      if (initial && rows.length) {
        const row = id ? rows.find(row => row.id === id) : rows.find(v => !isBusy(v.id)) || rows[0]
        if (row) choose(row)
      }
    } catch (e) {
      if (seq === request) videoError.value = e.message
    } finally {
      if (seq === request) loadingVideos.value = false
    }
  }
  watch([() => props.open, () => props.initialVideoId, () => props.initialLocalizationId], ([open]) => {
    ++request
    ++sourceRequest
    selectedVideo.value = null
    videoQuery.value = ''
    videos.value = []
    page.value = 1
    total.value = 0
    if (open) search(1, true)
  }, { immediate: true })
  watch(videoQuery, (value, old, onCleanup) => {
    if (!props.open || (!value && !old)) return
    ++request
    const timer = setTimeout(() => search(1), 280)
    onCleanup(() => clearTimeout(timer))
  }, { flush: 'sync' })
  return { videos, videoQuery, selectedVideoId, selectedVideo, page, hasMore, loadingVideos, videoError, search }
}
