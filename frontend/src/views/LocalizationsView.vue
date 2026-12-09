<script setup>
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useMessage } from 'naive-ui'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api.js'
import { fmtDateTime, fmtDuration, languageLabel, platformLabel } from '../format.js'
import { t } from '../i18n.js'
import { buildRevisePayload, emptyDraft, REVISE_TEXT_MAX, summarizeDraft } from '../localizationRevise.js'
import { useEvents } from '../stores.js'
import LocalizationCreateDialog from '../components/LocalizationCreateDialog.vue'
import LocalizationStageInspector from '../components/LocalizationStageInspector.vue'

const route = useRoute()
const router = useRouter()
const message = useMessage()
const events = useEvents()

const statusFilter = ref('all')
const searchQuery = ref('')
const loading = ref(false)
const createOpen = ref(false)
const createVideoId = ref(null)

const selectedBatchId = ref(null)
const selectedTaskId = ref(null)
const inspectorScope = ref('shared') // 'shared' | 'language'
const inspectorStage = ref('identify_speakers')

// Player state
const videoEl = ref(null)
const activeDubId = ref('') // '' = original, or String(task.id)
let pendingSeek = null

// Batch actions & delete confirmation <dialog>
const actionBusy = ref(false)
const deleteDialog = ref(null)
const deleteConfirmTitleId = 'vh-delete-batch-title'
let deletePointerOutside = false
let pollTimer = null

onMounted(async () => {
  loading.value = true
  try {
    await events.loadLocalizations({ page_size: 100 })
  } finally {
    loading.value = false
  }
  syncFromRoute()
  pollTimer = window.setInterval(() => {
    if (!events.connected) events.loadLocalizations({ page_size: 100 })
  }, 4000)
})

onUnmounted(() => {
  window.clearInterval(pollTimer)
})

function syncFromRoute() {
  if (route.params.batchId) {
    selectedBatchId.value = String(route.params.batchId)
  } else if (!selectedBatchId.value && filteredBatches.value.length) {
    selectBatch(filteredBatches.value[0], { updateUrl: false })
  }
  if (route.query.video) {
    createVideoId.value = Number(route.query.video)
    createOpen.value = true
  }
}

watch(() => route.params.batchId, (bid) => {
  if (bid && bid !== selectedBatchId.value) {
    const match = allBatches.value.find(b => b.id === String(bid))
    if (match) selectBatch(match, { updateUrl: false })
    else selectedBatchId.value = String(bid)
  }
})

watch(() => route.query.video, (vid) => {
  if (vid) {
    createVideoId.value = Number(vid)
    createOpen.value = true
  }
})

const allBatches = computed(() => events.localizationBatchList)

const filteredBatches = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return allBatches.value.filter((b) => {
    if (statusFilter.value === 'active' && !['pending', 'running'].includes(b.status)) return false
    if (statusFilter.value === 'completed' && b.status !== 'completed') return false
    if (statusFilter.value === 'failed' && !['failed', 'canceled', 'partial_failed'].includes(b.status)) return false
    if (!q) return true
    const title = (b.video?.title || '').toLowerCase()
    const langs = (b.tasks || []).map(task => `${task.language} ${languageLabel(task.language)}`.toLowerCase()).join(' ')
    return title.includes(q) || langs.includes(q) || String(b.video_id) === q
  })
})

watch(filteredBatches, (list) => {
  if (!list.length) return
  if (!selectedBatchId.value || !allBatches.value.some(b => b.id === selectedBatchId.value)) {
    selectBatch(list[0], { updateUrl: false })
  }
})

const selectedBatch = computed(() =>
  allBatches.value.find(b => b.id === selectedBatchId.value) || null,
)

watch(selectedBatch, (batch) => {
  if (!batch) return
  const tasks = batch.tasks || []
  if (!tasks.some(t => t.id === selectedTaskId.value)) {
    selectedTaskId.value = tasks[0]?.id ?? null
  }
  if (activeDubId.value && !tasks.some(t => String(t.id) === activeDubId.value && t.mp4_url)) {
    activeDubId.value = ''
  }
})

const selectedTask = computed(() => {
  const tasks = selectedBatch.value?.tasks || []
  return tasks.find(t => t.id === selectedTaskId.value) || tasks[0] || null
})

function pickDefaultStage(batch, preferredTask) {
  if (!batch) return { scope: 'shared', stage: 'source' }
  const sharedPlan = batch.shared_stage_plan || []
  if (batch.shared_failed_stage) return { scope: 'shared', stage: batch.shared_failed_stage }
  if (['pending', 'running'].includes(batch.status) && sharedPlan.includes(batch.shared_stage)) {
    return { scope: 'shared', stage: batch.shared_stage }
  }
  const task = preferredTask || batch.tasks?.[0]
  if (task) {
    const langPlan = task.language_stage_plan || batch.language_stage_plan || []
    if (task.failed_stage && langPlan.includes(task.failed_stage)) {
      return { scope: 'language', stage: task.failed_stage }
    }
    if (task.status === 'running' && langPlan.includes(task.stage)) {
      return { scope: 'language', stage: task.stage }
    }
    if (sharedPlan.includes('identify_speakers')) {
      return { scope: 'shared', stage: 'identify_speakers' }
    }
    if (langPlan.includes('match_voice')) {
      return { scope: 'language', stage: 'match_voice' }
    }
    if (langPlan.includes('translate')) {
      return { scope: 'language', stage: 'translate' }
    }
  }
  if (sharedPlan.includes('identify_speakers')) return { scope: 'shared', stage: 'identify_speakers' }
  return { scope: 'shared', stage: sharedPlan[sharedPlan.length - 1] || 'source' }
}

function selectBatch(batch, { updateUrl = true } = {}) {
  selectedBatchId.value = batch.id
  const firstDub = (batch.tasks || []).find(task => task.mp4_url)
  activeDubId.value = firstDub ? String(firstDub.id) : ''
  const preferredTask = firstDub || batch.tasks?.[0] || null
  selectedTaskId.value = preferredTask?.id ?? null
  const def = pickDefaultStage(batch, preferredTask)
  inspectorScope.value = def.scope
  inspectorStage.value = def.stage
  if (updateUrl && route.params.batchId !== batch.id) {
    router.replace({ name: 'localization-detail', params: { batchId: batch.id } })
  }
}

function selectSharedStage(stage) {
  inspectorScope.value = 'shared'
  inspectorStage.value = stage
}

function selectLanguageTab(task) {
  selectedTaskId.value = task.id
  const langPlan = task.language_stage_plan || selectedBatch.value?.language_stage_plan || []
  if (inspectorScope.value !== 'language' || !langPlan.includes(inspectorStage.value)) {
    inspectorScope.value = 'language'
    inspectorStage.value = task.failed_stage
      || (langPlan.includes(task.stage) ? task.stage : null)
      || (langPlan.includes('match_voice') ? 'match_voice' : langPlan[0] || 'translate')
  }
}

function onLangTabKeydown(e, index) {
  const tasks = selectedBatch.value?.tasks || []
  if (!tasks.length) return
  let nextIdx = index
  if (e.key === 'ArrowRight') nextIdx = (index + 1) % tasks.length
  else if (e.key === 'ArrowLeft') nextIdx = (index - 1 + tasks.length) % tasks.length
  else if (e.key === 'Home') nextIdx = 0
  else if (e.key === 'End') nextIdx = tasks.length - 1
  else return
  e.preventDefault()
  selectLanguageTab(tasks[nextIdx])
  nextTick(() => {
    const tabBtn = e.currentTarget?.parentElement?.querySelectorAll('[role="tab"]')?.[nextIdx]
    tabBtn?.focus()
  })
}

function selectLanguageStage(stage) {
  inspectorScope.value = 'language'
  inspectorStage.value = stage
}

// Player track switching preserving playback state
const completedDubs = computed(() =>
  (selectedBatch.value?.tasks || []).filter(task => task.mp4_url),
)
const activeDubTask = computed(() =>
  completedDubs.value.find(task => String(task.id) === activeDubId.value) || null,
)
const playerSrc = computed(() => {
  if (activeDubTask.value?.mp4_url) return activeDubTask.value.mp4_url
  if (selectedBatch.value?.video_id) return `/api/videos/${selectedBatch.value.video_id}/file`
  return ''
})
const activeSubtitleVtt = computed(() => {
  if (activeDubTask.value?.vtt_url) return activeDubTask.value.vtt_url
  const withSrc = (selectedBatch.value?.tasks || []).find(task => task.source_vtt_url)
  if (withSrc?.source_vtt_url) return withSrc.source_vtt_url
  return selectedTask.value?.vtt_url || ''
})

function switchDubTrack(dubTaskIdOrEmpty) {
  const el = videoEl.value
  const snap = el ? { time: el.currentTime, playing: !el.paused, rate: el.playbackRate } : null
  activeDubId.value = dubTaskIdOrEmpty
  if (snap) pendingSeek = { ...snap, src: playerSrc.value }
  if (dubTaskIdOrEmpty) {
    const targetTask = (selectedBatch.value?.tasks || []).find(t => String(t.id) === dubTaskIdOrEmpty)
    if (targetTask) selectedTaskId.value = targetTask.id
  }
}

function onCanPlay() {
  const el = videoEl.value
  if (!el) return
  if (pendingSeek && new URL(pendingSeek.src, window.location.href).href === el.currentSrc) {
    const { time, playing, rate } = pendingSeek
    pendingSeek = null
    el.currentTime = Math.min(time, el.duration || time)
    el.playbackRate = rate
    if (playing) el.play().catch(() => {})
  }
  const tracks = Array.from(el.textTracks)
  for (const track of tracks) {
    track.mode = activeSubtitleVtt.value ? 'showing' : 'disabled'
  }
}

function seekToMs(ms) {
  const el = videoEl.value
  if (!el) return
  const sec = Math.max(0, Number(ms) || 0) / 1000
  el.currentTime = sec
  el.play().catch(() => {})
  el.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
}

// Stage status computations
function sharedNodeState(batch, stage) {
  const plan = batch.shared_stage_plan || []
  const idx = plan.indexOf(stage)
  const step = batch.shared_steps?.[stage] || {}
  if (batch.shared_failed_stage === stage) return 'failed'
  if (batch.shared_stage === 'completed') {
    if (step.reused) return 'reused'
    return step.finished_at || step.started_at ? 'done' : 'done'
  }
  const curIdx = plan.indexOf(batch.shared_stage)
  if (curIdx >= 0) {
    if (idx < curIdx) return step.reused ? 'reused' : 'done'
    if (idx === curIdx) return batch.status === 'canceled' ? 'skipped' : 'current'
  }
  return step.finished_at ? (step.reused ? 'reused' : 'done') : 'waiting'
}

function langNodeState(task, stage) {
  const plan = task.language_stage_plan || []
  const idx = plan.indexOf(stage)
  const step = task.steps?.[stage] || {}
  if (task.failed_stage === stage) return 'failed'
  if (task.status === 'completed') return step.reused ? 'reused' : 'done'
  const curIdx = plan.indexOf(task.stage)
  if (curIdx >= 0) {
    if (idx < curIdx) return step.reused ? 'reused' : 'done'
    if (idx === curIdx) return task.status === 'running' ? 'current' : 'waiting'
  }
  return step.finished_at ? (step.reused ? 'reused' : 'done') : 'waiting'
}

function stateBadgeClass(state) {
  switch (state) {
    case 'done':
    case 'reused':
      return 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
    case 'current':
      return 'border-indigo-500 bg-indigo-500/15 text-indigo-300'
    case 'failed':
      return 'border-red-500/50 bg-red-500/15 text-red-300'
    default:
      return 'border-zinc-800 bg-zinc-950/50 text-zinc-400'
  }
}

function batchBadgeClass(status) {
  switch (status) {
    case 'completed': return 'bg-emerald-500/15 text-emerald-300'
    case 'partial':
    case 'partial_failed': return 'bg-amber-500/15 text-amber-300'
    case 'running':
    case 'pending': return 'bg-indigo-500/15 text-indigo-300'
    case 'failed': return 'bg-red-500/15 text-red-300'
    default: return 'bg-zinc-800 text-zinc-400'
  }
}

function modeLabel(batch) {
  if (batch.mode === 'interpret' && batch.interpret_provider === 'volc') return t('localization.volcStyle')
  if (batch.mode === 'interpret') return t('localization.interpretProviders.openai')
  return t(`localization.modes.${batch.mode}`)
}

// Create dialog helpers
function openCreateDialog(videoId = null) {
  createVideoId.value = videoId
  createOpen.value = true
}
function closeCreateDialog() {
  createOpen.value = false
  if (route.query.video) {
    const q = { ...route.query }
    delete q.video
    router.replace({ path: route.path, query: q })
  }
}
async function onBatchCreated(batch) {
  events.localizationBatches[batch.id] = batch
  selectBatch(batch)
  message.success(t('localization.stages.pending'))
}

// Cancel / Retry / Delete batch
async function cancelOrDeleteBatch(batch) {
  if (actionBusy.value) return
  actionBusy.value = true
  try {
    const res = await api.deleteLocalizationBatch(batch.id)
    if (res?.deleted) {
      events.removeLocalBatch(batch.id)
      selectedBatchId.value = null
      router.replace({ name: 'localizations' })
    }
    await events.loadLocalizations({ page_size: 100 })
  } catch (e) {
    message.error(e.message)
  } finally {
    actionBusy.value = false
  }
}

async function retryBatch(batch) {
  if (actionBusy.value) return
  actionBusy.value = true
  try {
    const res = await api.retryLocalizationBatch(batch.id)
    if (res?.batch) events.localizationBatches[res.batch.id] = res.batch
  } catch (e) {
    message.error(e.message)
  } finally {
    actionBusy.value = false
  }
}

function openDeleteConfirm() {
  deleteDialog.value?.showModal()
}
function closeDeleteConfirm() {
  deleteDialog.value?.close()
}
function onDeleteClose() {
  if (deleteDialog.value) deleteDialog.value.returnValue = ''
}
function onDeletePointerDown(e) {
  if (e.target !== deleteDialog.value) { deletePointerOutside = false; return }
  const r = deleteDialog.value.getBoundingClientRect()
  deletePointerOutside = e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom
}
function onDeletePointerUp(e) {
  if (deletePointerOutside && e.target === deleteDialog.value) {
    const r = deleteDialog.value.getBoundingClientRect()
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) {
      closeDeleteConfirm()
    }
  }
  deletePointerOutside = false
}
async function confirmDeleteBatch() {
  const batch = selectedBatch.value
  closeDeleteConfirm()
  if (batch) await cancelOrDeleteBatch(batch)
}

const isBatchActive = (b) => b && ['pending', 'running'].includes(b.status)
const hasFailedTasks = (b) => b && (b.tasks || []).some(task => ['failed', 'canceled'].includes(task.status))

// Re-dub with the saved translation (completed Volcengine original-voice tasks only)
const redubDialog = ref(null)
const redubTitleId = 'vh-redub-title'
const redubBusy = ref(false)
const redubError = ref('')
const redubLimitMode = ref('auto') // 'auto' | 'limit'
const redubMaxSpeakers = ref('')
let redubPointerOutside = false

const canRedub = (task) => !!task && task.status === 'completed' && task.mode === 'interpret'
  && task.interpret_provider === 'volc' && task.providers?.asr === 'volc'
const redubTask = computed(() => (canRedub(selectedTask.value) ? selectedTask.value : null))

function openRedubDialog() {
  redubError.value = ''
  redubLimitMode.value = 'auto'
  redubMaxSpeakers.value = ''
  redubDialog.value?.showModal()
}
function closeRedubDialog() {
  if (redubBusy.value) return
  redubDialog.value?.close()
}
function onRedubPointerDown(e) {
  if (e.target !== redubDialog.value) { redubPointerOutside = false; return }
  const r = redubDialog.value.getBoundingClientRect()
  redubPointerOutside = e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom
}
function onRedubPointerUp(e) {
  if (redubPointerOutside && e.target === redubDialog.value) closeRedubDialog()
  redubPointerOutside = false
}
async function submitRedub() {
  const task = redubTask.value
  if (!task || redubBusy.value) return
  let body
  if (redubLimitMode.value === 'limit') {
    const n = Number(redubMaxSpeakers.value)
    if (redubMaxSpeakers.value === '' || !Number.isInteger(n) || n < 1 || n > 32) return
    body = { max_speakers: n }
  }
  redubBusy.value = true
  redubError.value = ''
  try {
    const res = await api.redubLocalization(task.video_id, task.id, body)
    if (res?.batch) {
      events.localizationBatches[res.batch.id] = res.batch
      redubBusy.value = false
      redubDialog.value?.close()
      selectBatch(res.batch)
      message.success(t('localization.redub.started'))
    }
  } catch (e) {
    redubError.value = e.message
  } finally {
    redubBusy.value = false
  }
}

// Revise a completed task (compliance text overrides / voice overrides). Drafts are isolated per source task
// and survive stage/task switching; they are only cleared on success or explicit discard.
const drafts = reactive({})
const reviseErrors = reactive({})
const reviseBusyTaskId = ref(null)

const currentDraft = computed(() => (selectedTask.value ? drafts[selectedTask.value.id] || null : null))
const draftSummary = computed(() => summarizeDraft(currentDraft.value))
const hasDraftEntries = computed(() => {
  const d = currentDraft.value
  return !!d && (Object.keys(d.text).length > 0 || Object.keys(d.voice).length > 0)
})
const videoBusy = computed(() => {
  const vid = selectedBatch.value?.video_id
  return allBatches.value.some(b => b.video_id === vid && isBatchActive(b))
})
const reviseSubmitting = computed(() => reviseBusyTaskId.value != null)
const revisionProp = computed(() => {
  const task = selectedTask.value
  const completed = !!task && task.status === 'completed'
  return {
    editable: completed && !reviseSubmitting.value,
    blockReason: completed ? '' : t('localization.revise.onlyCompleted'),
    draft: currentDraft.value,
  }
})
const reviseBlockReason = computed(() => {
  if (reviseSubmitting.value) return t('localization.revise.submitting')
  if (videoBusy.value) return t('localization.revise.busy')
  if (draftSummary.value.invalid > 0) return ''
  if (draftSummary.value.changed === 0) return t('localization.revise.noChange')
  return ''
})
const canSubmitRevise = computed(() =>
  !reviseSubmitting.value && !videoBusy.value && draftSummary.value.invalid === 0 && draftSummary.value.changed > 0,
)

function ensureDraft(taskId) {
  if (!drafts[taskId]) drafts[taskId] = emptyDraft()
  return drafts[taskId]
}
function onSetText(cueId, value, base) {
  const task = selectedTask.value
  if (!task || reviseSubmitting.value) return
  const draft = ensureDraft(task.id)
  if (value === null) delete draft.text[cueId]
  else draft.text[cueId] = { value, base }
}
function onSetVoice(speakerId, value, base) {
  const task = selectedTask.value
  if (!task || reviseSubmitting.value) return
  const draft = ensureDraft(task.id)
  if (value === null) delete draft.voice[speakerId]
  else draft.voice[speakerId] = { value, base }
}
function discardDraft() {
  const task = selectedTask.value
  if (!task || reviseSubmitting.value) return
  delete drafts[task.id]
  delete reviseErrors[task.id]
}
async function submitRevise() {
  const task = selectedTask.value
  if (!task || !canSubmitRevise.value) return
  const body = buildRevisePayload(drafts[task.id])
  if (!Object.keys(body).length) return
  reviseBusyTaskId.value = task.id
  delete reviseErrors[task.id]
  try {
    const res = await api.reviseLocalization(task.video_id, task.id, body)
    if (res?.batch) {
      const batch = res.batch.tasks || !res.tasks ? res.batch : { ...res.batch, tasks: res.tasks }
      events.localizationBatches[batch.id] = batch
      delete drafts[task.id]
      selectBatch(batch)
      message.success(t('localization.revise.started'))
    }
  } catch (e) {
    reviseErrors[task.id] = e.message
  } finally {
    reviseBusyTaskId.value = null
  }
}
</script>

<template>
  <div class="mx-auto flex w-full max-w-[1440px] flex-col gap-5 p-6">
    <!-- Top Header -->
    <header class="flex flex-wrap items-center justify-between gap-4">
      <div>
        <h1 class="text-xl font-semibold text-zinc-100">{{ t('localization.workbenchTitle') }}</h1>
        <p class="mt-0.5 text-xs text-zinc-400">{{ t('localization.workbenchSubtitle') }}</p>
      </div>
      <button
        type="button"
        @click="openCreateDialog(null)"
        class="inline-flex min-h-10 items-center gap-1.5 rounded-xl bg-indigo-500 px-4 text-xs font-medium text-white shadow-lg shadow-indigo-500/20 hover:bg-indigo-400 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400"
      >
        <span>+</span>
        <span>{{ t('localization.newBatch') }}</span>
      </button>
    </header>

    <!-- Main Master-Detail Split -->
    <div class="flex min-h-0 flex-1 flex-col gap-5 lg:flex-row">
      <!-- Left Queue -->
      <aside class="flex w-full shrink-0 flex-col gap-3 lg:w-80 xl:w-96">
        <div class="space-y-2 rounded-xl border border-zinc-800 bg-zinc-900/60 p-3">
          <input
            v-model="searchQuery"
            type="search"
            :placeholder="t('localization.searchBatches')"
            class="min-h-8 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-xs text-zinc-200 placeholder-zinc-500 focus:border-indigo-500 focus:outline-none"
          />
          <div class="flex flex-wrap gap-1">
            <button
              v-for="key in ['all', 'active', 'completed', 'failed']"
              :key="key"
              type="button"
              @click="statusFilter = key"
              class="rounded-lg px-2.5 py-1 text-[11px] font-medium transition-colors"
              :class="statusFilter === key
                ? 'bg-indigo-500/20 text-indigo-300'
                : 'text-zinc-400 hover:bg-zinc-800/70 hover:text-zinc-200'"
            >
              {{ t(`localization.filters.${key}`) }}
            </button>
          </div>
        </div>

        <div v-if="loading && !allBatches.length" class="rounded-xl border border-zinc-800 bg-zinc-900/40 p-6 text-center text-xs text-zinc-500">
          {{ t('common.loading') }}
        </div>
        <div v-else-if="!filteredBatches.length" class="rounded-xl border border-zinc-800 bg-zinc-900/40 p-6 text-center space-y-2">
          <div class="text-xs font-medium text-zinc-300">{{ t('localization.queueEmpty') }}</div>
          <p class="text-[11px] leading-relaxed text-zinc-500">{{ t('localization.queueEmptyHint') }}</p>
        </div>

        <div v-else class="space-y-2 overflow-y-auto pr-1 lg:max-h-[calc(100vh-14rem)]">
          <button
            v-for="batch in filteredBatches"
            :key="batch.id"
            type="button"
            @click="selectBatch(batch)"
            class="w-full rounded-xl border p-3 text-left transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400"
            :class="selectedBatch?.id === batch.id
              ? 'border-indigo-500 bg-indigo-500/10'
              : 'border-zinc-800 bg-zinc-900/60 hover:border-zinc-700'"
          >
            <div class="flex gap-2.5">
              <div class="vh-media-frame relative h-12 w-20 shrink-0 overflow-hidden rounded-lg bg-zinc-950">
                <img
                  v-if="batch.video?.has_thumbnail"
                  :src="`/api/videos/${batch.video_id}/thumbnail`"
                  :alt="batch.video?.title || ''"
                  loading="lazy"
                  class="h-full w-full object-cover"
                />
                <span v-if="batch.video?.duration" class="vh-media-badge absolute bottom-0.5 right-0.5 rounded bg-black/75 px-1 font-mono text-[9px] text-zinc-100">
                  {{ fmtDuration(batch.video.duration) }}
                </span>
              </div>
              <div class="min-w-0 flex-1 space-y-1">
                <div class="flex items-start justify-between gap-2">
                  <div class="truncate text-xs font-medium text-zinc-100">
                    {{ batch.video?.title || `#${batch.video_id}` }}
                  </div>
                  <span class="shrink-0 rounded-full px-2 py-0.5 text-[10px] font-medium" :class="batchBadgeClass(batch.status)">
                    {{ t(`localization.batchStatus.${batch.status}`) }}
                  </span>
                </div>
                <div class="text-[11px] text-zinc-500">{{ modeLabel(batch) }}</div>
                <div class="flex flex-wrap gap-1">
                  <span v-for="task in (batch.tasks || [])" :key="task.id"
                    class="inline-flex items-center gap-1 rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-zinc-300">
                    <span class="h-1.5 w-1.5 rounded-full"
                      :class="task.status === 'completed' ? 'bg-emerald-400' : task.status === 'failed' ? 'bg-red-400' : task.status === 'running' ? 'bg-indigo-400' : 'bg-zinc-500'">
                    </span>
                    {{ languageLabel(task.language) }}
                  </span>
                </div>
              </div>
            </div>
            <div v-if="isBatchActive(batch)" class="mt-2 h-1 overflow-hidden rounded-full bg-zinc-800">
              <div class="h-full bg-indigo-500 transition-[width] duration-300" :style="{ width: `${Math.round((batch.progress || 0) * 100)}%` }"></div>
            </div>
          </button>
        </div>
      </aside>

      <!-- Right Detail Workbench -->
      <main class="min-w-0 flex-1 space-y-4">
        <div v-if="!selectedBatch" class="flex min-h-64 items-center justify-center rounded-xl border border-dashed border-zinc-800 bg-zinc-900/40 p-8 text-xs text-zinc-500">
          {{ t('localization.selectPrompt') }}
        </div>

        <template v-else>
          <!-- Batch Header -->
          <section class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-4">
            <div class="flex flex-wrap items-start justify-between gap-3">
              <div class="min-w-0 space-y-1">
                <div class="flex flex-wrap items-center gap-2">
                  <h2 class="truncate text-base font-semibold text-zinc-100">
                    {{ selectedBatch.video?.title || `Video #${selectedBatch.video_id}` }}
                  </h2>
                  <span class="rounded-full px-2.5 py-0.5 text-[11px] font-medium" :class="batchBadgeClass(selectedBatch.status)">
                    {{ t(`localization.batchStatus.${selectedBatch.status}`) }}
                  </span>
                </div>
                <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-zinc-400">
                  <span v-if="selectedBatch.video?.platform">{{ platformLabel(selectedBatch.video.platform) }}</span>
                  <span>{{ modeLabel(selectedBatch) }}</span>
                  <span v-if="selectedBatch.source_language">{{ t('localization.originalLanguage') }}: {{ languageLabel(selectedBatch.source_language) }}</span>
                  <span>{{ fmtDateTime(selectedBatch.created_at) }}</span>
                </div>
              </div>
              <div class="flex flex-wrap items-center gap-2">
                <router-link :to="`/video/${selectedBatch.video_id}`"
                  class="rounded-lg border border-zinc-700 px-3 py-1.5 text-xs text-zinc-300 hover:border-zinc-500">
                  {{ t('localization.viewVideoDetail') }} ↗
                </router-link>
                <button v-if="isBatchActive(selectedBatch)" type="button" :disabled="actionBusy"
                  @click="cancelOrDeleteBatch(selectedBatch)"
                  class="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-xs text-amber-300 hover:bg-amber-500/20 disabled:opacity-40">
                  {{ t('localization.cancelBatch') }}
                </button>
                <template v-else>
                  <button v-if="hasFailedTasks(selectedBatch)" type="button" :disabled="actionBusy"
                    @click="retryBatch(selectedBatch)"
                    class="rounded-lg border border-indigo-500/40 bg-indigo-500/15 px-3 py-1.5 text-xs text-indigo-300 hover:bg-indigo-500/25 disabled:opacity-40">
                    {{ t('localization.retryBatch') }}
                  </button>
                  <button type="button" :disabled="actionBusy" @click="openDeleteConfirm"
                    class="rounded-lg border border-red-500/40 px-3 py-1.5 text-xs text-red-300 hover:bg-red-500/15 disabled:opacity-40">
                    {{ t('localization.deleteBatch') }}
                  </button>
                </template>
              </div>
            </div>
            <p v-if="selectedBatch.error" class="mt-3 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
              {{ selectedBatch.error }}
            </p>
          </section>

          <!-- Seamless Integrated Dub + Subtitle Player -->
          <section v-if="selectedBatch.video?.file_exists && playerSrc" class="overflow-hidden rounded-xl border border-zinc-800 bg-zinc-900/60">
            <div class="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800 px-4 py-2.5 text-xs">
              <span class="font-medium text-zinc-300">{{ t('localization.audioVersion') }}</span>
              <div class="flex flex-wrap gap-1.5">
                <button
                  type="button"
                  @click="switchDubTrack('')"
                  class="rounded-lg border px-2.5 py-1 text-xs transition-colors"
                  :class="activeDubId === ''
                    ? 'border-indigo-500 bg-indigo-500/20 text-indigo-300 font-medium'
                    : 'border-zinc-700 bg-zinc-950 text-zinc-400 hover:text-zinc-200'"
                >
                  {{ t('localization.originalAudio') }}
                </button>
                <button
                  v-for="dub in completedDubs"
                  :key="dub.id"
                  type="button"
                  @click="switchDubTrack(String(dub.id))"
                  class="rounded-lg border px-2.5 py-1 text-xs transition-colors"
                  :class="activeDubId === String(dub.id)
                    ? 'border-indigo-500 bg-indigo-500/20 text-indigo-300 font-medium'
                    : 'border-zinc-700 bg-zinc-950 text-zinc-400 hover:text-zinc-200'"
                >
                  {{ languageLabel(dub.language) }} · {{ t('localization.generatedAudio') }}
                </button>
              </div>
            </div>
            <div class="bg-black">
              <video
                ref="videoEl"
                :key="`${selectedBatch.video_id}-${playerSrc}`"
                :src="playerSrc"
                :poster="selectedBatch.video?.has_thumbnail ? `/api/videos/${selectedBatch.video_id}/thumbnail` : undefined"
                controls
                playsinline
                crossorigin="anonymous"
                @canplay="onCanPlay"
                class="mx-auto max-h-[42vh] w-full bg-black"
              >
                <track
                  v-if="activeSubtitleVtt"
                  :key="activeSubtitleVtt"
                  :src="activeSubtitleVtt"
                  :label="activeDubTask ? languageLabel(activeDubTask.language) : t('localization.originalSrt')"
                  kind="subtitles"
                  default
                />
              </video>
            </div>
          </section>

          <!-- Two-Tier Clickable Pipeline -->
          <section class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 space-y-4">
            <!-- Row 1: Shared Preprocessing -->
            <div class="space-y-2">
              <div class="flex items-center justify-between gap-2 text-xs">
                <span class="font-medium text-zinc-300">{{ t('localization.sharedTier') }}</span>
                <span class="font-mono text-[11px] text-zinc-500">
                  {{ Math.round((selectedBatch.shared_progress || 0) * 100) }}%
                </span>
              </div>
              <div class="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                <button
                  v-for="(stage, idx) in (selectedBatch.shared_stage_plan || [])"
                  :key="`shared-${stage}`"
                  type="button"
                  @click="selectSharedStage(stage)"
                  class="flex flex-col items-start gap-1 rounded-xl border px-3 py-2.5 text-left transition-all focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400"
                  :class="[
                    stateBadgeClass(sharedNodeState(selectedBatch, stage)),
                    inspectorScope === 'shared' && inspectorStage === stage ? 'ring-2 ring-indigo-400' : 'hover:border-zinc-500',
                  ]"
                >
                  <div class="flex w-full items-center justify-between gap-2 text-[11px]">
                    <span class="font-mono opacity-75">0{{ idx + 1 }}</span>
                    <span>{{ t(`localization.stepStates.${sharedNodeState(selectedBatch, stage)}`) }}</span>
                  </div>
                  <div class="text-xs font-medium">{{ t(`localization.stages.${stage}`) }}</div>
                </button>
              </div>
            </div>

            <!-- Row 2: Per-Language Tabs + Stages -->
            <div v-if="(selectedBatch.tasks || []).length" class="space-y-3 border-t border-zinc-800 pt-4">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="text-xs font-medium text-zinc-300">{{ t('localization.languageTier') }}</span>
                <div role="tablist" :aria-label="t('localization.targets')" class="flex flex-wrap gap-1 border-b border-zinc-800 pb-1">
                  <button
                    v-for="(task, tIdx) in selectedBatch.tasks"
                    :key="task.id"
                    type="button"
                    role="tab"
                    :aria-selected="selectedTask?.id === task.id"
                    :tabindex="selectedTask?.id === task.id ? 0 : -1"
                    @click="selectLanguageTab(task)"
                    @keydown="onLangTabKeydown($event, tIdx)"
                    class="inline-flex items-center gap-1.5 rounded-t-lg border-b-2 px-3 py-1.5 text-xs transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400"
                    :class="selectedTask?.id === task.id
                      ? 'border-indigo-400 bg-indigo-500/15 text-indigo-300 font-semibold'
                      : 'border-transparent text-zinc-400 hover:bg-zinc-800/60 hover:text-zinc-200'"
                  >
                    <span class="h-1.5 w-1.5 rounded-full"
                      :class="task.status === 'completed' ? 'bg-emerald-400' : task.status === 'failed' ? 'bg-red-400' : task.status === 'running' ? 'bg-indigo-400' : 'bg-zinc-500'">
                    </span>
                    <span>{{ languageLabel(task.language) }}</span>
                    <span class="font-mono text-[10px] opacity-75">
                      {{ task.status === 'completed' ? '100%' : `${Math.round((task.progress || 0) * 100)}%` }}
                    </span>
                  </button>
                </div>
              </div>

              <div v-if="selectedTask" class="grid gap-2 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-5">
                <button
                  v-for="(stage, idx) in (selectedTask.language_stage_plan || selectedBatch.language_stage_plan || [])"
                  :key="`lang-${selectedTask.id}-${stage}`"
                  type="button"
                  @click="selectLanguageStage(stage)"
                  class="flex flex-col items-start gap-1 rounded-xl border px-3 py-2.5 text-left transition-all focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400"
                  :class="[
                    stateBadgeClass(langNodeState(selectedTask, stage)),
                    inspectorScope === 'language' && inspectorStage === stage ? 'ring-2 ring-indigo-400' : 'hover:border-zinc-500',
                  ]"
                >
                  <div class="flex w-full items-center justify-between gap-2 text-[11px]">
                    <span class="font-mono opacity-75">0{{ idx + 1 }}</span>
                    <span>{{ t(`localization.stepStates.${langNodeState(selectedTask, stage)}`) }}</span>
                  </div>
                  <div class="text-xs font-medium">{{ t(`localization.stages.${stage}`) }}</div>
                </button>
              </div>
              <p v-if="selectedTask?.error" class="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
                {{ languageLabel(selectedTask.language) }}: {{ selectedTask.error }}
              </p>
              <div v-if="redubTask || (selectedTask && selectedTask.status === 'completed')" class="flex flex-wrap justify-end gap-2">
                <router-link v-if="selectedTask && selectedTask.status === 'completed'"
                  :to="{ path: '/uploads', query: { video: selectedBatch.video_id, localization: selectedTask.id } }"
                  class="inline-flex min-h-8 items-center rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 text-xs font-medium text-emerald-300 hover:bg-emerald-500/25">
                  {{ t('uploads.uploadThisLang') }} ↗
                </router-link>
                <button v-if="redubTask" type="button" :disabled="actionBusy || isBatchActive(selectedBatch)" @click="openRedubDialog"
                  class="min-h-8 rounded-lg border border-indigo-500/40 bg-indigo-500/15 px-3 text-xs text-indigo-300 hover:bg-indigo-500/25 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400 disabled:opacity-40">
                  {{ t('localization.redub.action') }}
                </button>
              </div>
            </div>
          </section>

          <!-- Draft revision bar (per source task) -->
          <section v-if="hasDraftEntries" role="region" :aria-label="t('localization.revise.edit')"
            class="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="font-medium text-amber-200">
                {{ languageLabel(selectedTask?.language) }} · {{ t('localization.revise.draftCount', { count: draftSummary.changed }) }}
              </span>
              <div class="flex items-center gap-2">
                <button type="button" :disabled="reviseSubmitting" @click="discardDraft"
                  class="min-h-8 rounded-lg border border-zinc-700 px-3 text-zinc-300 hover:border-zinc-500 disabled:opacity-40">
                  {{ t('localization.revise.discard') }}
                </button>
                <button type="button" :disabled="!canSubmitRevise" @click="submitRevise"
                  class="min-h-8 rounded-lg bg-indigo-500 px-3 font-medium text-white hover:bg-indigo-400 disabled:opacity-40">
                  {{ reviseSubmitting ? t('localization.revise.submitting') : t('localization.revise.submit') }}
                </button>
              </div>
            </div>
            <p v-if="draftSummary.invalid > 0" class="text-red-300">
              {{ t('localization.revise.textEmpty') }} / {{ t('localization.revise.textTooLong', { max: REVISE_TEXT_MAX }) }}
            </p>
            <p v-else-if="reviseBlockReason" class="text-amber-300">{{ reviseBlockReason }}</p>
            <p v-if="selectedTask && reviseErrors[selectedTask.id]" role="alert"
              class="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-red-300">
              {{ reviseErrors[selectedTask.id] }}
            </p>
          </section>

          <!-- Clickable Stage Detail Inspector -->
          <LocalizationStageInspector
            :batch="selectedBatch"
            :selected-task="selectedTask"
            :scope="inspectorScope"
            :stage="inspectorStage"
            :revision="revisionProp"
            @seek="seekToMs"
            @play-dub="task => switchDubTrack(String(task.id))"
            @set-text="onSetText"
            @set-voice="onSetVoice"
          />
        </template>
      </main>
    </div>

    <!-- Create Localization Modal -->
    <LocalizationCreateDialog
      :open="createOpen"
      :initial-video-id="createVideoId"
      :active-batches="allBatches"
      @close="closeCreateDialog"
      @created="onBatchCreated"
    />

    <!-- Native Delete Batch Confirmation <dialog> -->
    <dialog
      ref="deleteDialog"
      class="vh-dialog vh-dialog-sm"
      closedby="any"
      :aria-labelledby="deleteConfirmTitleId"
      @close="onDeleteClose"
      @cancel.prevent="closeDeleteConfirm"
      @pointerdown="onDeletePointerDown"
      @pointerup="onDeletePointerUp"
    >
      <div class="rounded-2xl border border-zinc-700 bg-zinc-900 p-5 text-zinc-100 shadow-2xl space-y-4">
        <h3 :id="deleteConfirmTitleId" class="text-sm font-semibold">
          {{ t('localization.deleteBatchTitle') }}
        </h3>
        <p class="text-xs leading-relaxed text-zinc-400">
          {{ t('localization.deleteBatchDesc', { count: selectedBatch?.tasks?.length || 0 }) }}
        </p>
        <div class="flex justify-end gap-2">
          <button type="button" @click="closeDeleteConfirm"
            class="min-h-8 rounded-lg border border-zinc-700 px-3 text-xs text-zinc-300 hover:border-zinc-500">
            {{ t('localization.keepResult') }}
          </button>
          <button type="button" @click="confirmDeleteBatch"
            class="min-h-8 rounded-lg bg-red-500 px-3.5 text-xs font-medium text-white hover:bg-red-400">
            {{ t('localization.deleteBatch') }}
          </button>
        </div>
      </div>
    </dialog>

    <!-- Re-dub with saved translation confirmation -->
    <dialog
      ref="redubDialog"
      class="vh-dialog vh-dialog-sm"
      closedby="any"
      :aria-labelledby="redubTitleId"
      @cancel="redubBusy && $event.preventDefault()"
      @pointerdown="onRedubPointerDown"
      @pointerup="onRedubPointerUp"
    >
      <form
        class="rounded-2xl border border-zinc-700 bg-zinc-900 p-5 text-zinc-100 shadow-2xl space-y-4"
        @submit.prevent="submitRedub"
      >
        <h3 :id="redubTitleId" class="text-sm font-semibold">{{ t('localization.redub.title') }}</h3>
        <p class="text-xs leading-relaxed text-zinc-400">
          {{ t('localization.redub.intro', { language: redubTask ? languageLabel(redubTask.language) : '' }) }}
        </p>
        <p class="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs leading-relaxed text-amber-200">
          {{ t('localization.redub.costNote') }}
        </p>
        <fieldset class="space-y-2 text-xs text-zinc-300">
          <legend class="mb-1 font-medium text-zinc-200">{{ t('localization.redub.speakersLegend') }}</legend>
          <label class="flex items-center gap-2">
            <input v-model="redubLimitMode" type="radio" name="redub-speakers" value="auto" class="accent-indigo-500" />
            <span>{{ t('localization.redub.auto') }}</span>
          </label>
          <label class="flex items-center gap-2">
            <input v-model="redubLimitMode" type="radio" name="redub-speakers" value="limit" class="accent-indigo-500" />
            <span>{{ t('localization.redub.limit') }}</span>
          </label>
          <div v-if="redubLimitMode === 'limit'" class="space-y-1 pl-6">
            <label for="vh-redub-max-speakers" class="block text-zinc-300">{{ t('localization.redub.limitLabel') }}</label>
            <input
              id="vh-redub-max-speakers"
              v-model="redubMaxSpeakers"
              type="number"
              min="1"
              max="32"
              step="1"
              inputmode="numeric"
              required
              aria-describedby="vh-redub-limit-hint"
              class="min-h-8 w-24 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-xs text-zinc-200 focus:border-indigo-500 focus:outline-none"
            />
            <p id="vh-redub-limit-hint" class="text-[11px] text-zinc-500">{{ t('localization.redub.limitHint') }}</p>
          </div>
        </fieldset>
        <p v-if="redubError" role="alert" class="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
          {{ redubError }}
        </p>
        <div class="flex justify-end gap-2">
          <button type="button" :disabled="redubBusy" @click="closeRedubDialog"
            class="min-h-8 rounded-lg border border-zinc-700 px-3 text-xs text-zinc-300 hover:border-zinc-500 disabled:opacity-40">
            {{ t('localization.redub.cancel') }}
          </button>
          <button type="submit" :disabled="redubBusy"
            class="min-h-8 rounded-lg bg-indigo-500 px-3.5 text-xs font-medium text-white hover:bg-indigo-400 disabled:opacity-40">
            {{ redubBusy ? t('localization.redub.submitting') : t('localization.redub.submit') }}
          </button>
        </div>
      </form>
    </dialog>
  </div>
</template>
