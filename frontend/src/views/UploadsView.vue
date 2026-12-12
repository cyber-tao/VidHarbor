<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useMessage } from 'naive-ui'
import { useRoute, useRouter } from 'vue-router'
import QueueStatus from '../components/QueueStatus.vue'
import { useQueueSelection } from '../useQueueSelection.js'
import { localDateTime, scheduledTime, timeZone } from '../forms.js'
import { api } from '../api.js'
import { fmtDateTime, fmtSize, fmtTime, languageLabel, platformLabel } from '../format.js'
import { isZh, t } from '../i18n.js'
import { useEvents } from '../stores.js'
import PlatformTag from '../components/PlatformTag.vue'
import UploadCreateDialog from '../components/UploadCreateDialog.vue'
import AgentReviews from '../components/AgentReviews.vue'

const route = useRoute()
const router = useRouter()
const message = useMessage()
const events = useEvents()

const statusFilter = ref('all')
const platformFilter = ref('all')
const searchQuery = ref('')
const createOpen = ref(false)
const createVideoId = ref(null)
const createLocId = ref(null)

const actionBusy = ref(false)
const platformsMeta = ref([])
const agentEnabled = ref(false)
const editingMeta = ref(false)
const editForm = reactive({
  expected_updated_at: '',
  expected_execution_id: '',
  title: '',
  category_id: '',
  category_name: '',
  tagsText: '',
  description: '',
  visibility: 'private',
  scheduled_at: '',
  subtitle_mode: 'native',
})
const lightboxImg = ref(null)
const drafts = new Map()
onMounted(async () => {
  try {
    const res = await api.uploadPlatforms()
    platformsMeta.value = res.platforms
    agentEnabled.value = res.agent_enabled
  } catch (e) { message.error(e.message) }
})

watch(() => [route.query.video, route.query.localization], ([vid]) => {
  if (vid) {
    createVideoId.value = Number(vid)
    createLocId.value = route.query.localization ? Number(route.query.localization) : null
    createOpen.value = true
  }
}, { immediate: true })

const allUploads = computed(() => events.uploadList)

const filteredUploads = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return allUploads.value.filter((u) => {
    if (statusFilter.value === 'active' && !['pending', 'running'].includes(u.status)) return false
    if (statusFilter.value === 'completed' && u.status !== 'completed') return false
    if (statusFilter.value === 'failed' && !['failed', 'canceled'].includes(u.status)) return false
    if (platformFilter.value !== 'all' && u.platform !== platformFilter.value) return false
    if (!q) return true
    const title = (u.metadata?.title || u.video?.title || '').toLowerCase()
    const rid = (u.remote_id || '').toLowerCase()
    return title.includes(q) || rid.includes(q) || String(u.id) === q
  })
})

const {
  selected: selectedTask, selectedId: selectedTaskId, select: selectTask, loading: detailLoading,
  detailError, loadSelected, listEl, detailEl, showDetail, backToList,
} = useQueueSelection('uploads', filteredUploads)

watch(selectedTaskId, (next, prev) => {
  if (editingMeta.value && prev) drafts.set(prev, { ...editForm })
  editingMeta.value = drafts.has(next)
  if (editingMeta.value) Object.assign(editForm, drafts.get(next))
})
watch(() => editForm.visibility, vis => {
  if (vis !== 'scheduled') editForm.scheduled_at = ''
})
function discardMeta() {
  drafts.delete(selectedTaskId.value)
  editingMeta.value = false
}

function isTaskActive(u) {
  return u && (u.status === 'pending' || u.status === 'running')
}

function statusBadgeClass(status) {
  if (status === 'review') return 'bg-amber-500/15 text-amber-300'
  if (status === 'completed') return 'bg-emerald-500/15 text-emerald-300'
  if (status === 'failed') return 'bg-red-500/15 text-red-300'
  if (status === 'canceled') return 'bg-zinc-700/60 text-zinc-400'
  return 'bg-indigo-500/15 text-indigo-300'
}

function stepCardClass(state) {
  if (state === 'completed') return 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
  if (state === 'running') return 'border-indigo-500/60 bg-indigo-500/15 text-indigo-300'
  if (state === 'deferred' || state === 'uncertain') return 'border-amber-500/40 bg-amber-500/10 text-amber-300'
  if (state === 'failed') return 'border-red-500/50 bg-red-500/10 text-red-300'
  if (state === 'canceled') return 'border-zinc-700 bg-zinc-900 text-zinc-500'
  return 'border-zinc-800 bg-zinc-950/60 text-zinc-500'
}

function stepState(task, stage) {
  if (stage === 'upload_subtitle' && task.subtitle_status === 'pending') return 'running'
  if (stage === 'upload_subtitle' && ['deferred', 'uncertain', 'failed'].includes(task.subtitle_status)) return task.subtitle_status
  const step = task?.steps?.[stage]
  if (step?.status) return step.status
  if (task?.failed_stage === stage) return 'failed'
  if (task?.status === 'running' && task?.stage === stage) return 'running'
  if (task?.status === 'completed') return 'completed'
  return 'pending'
}

const activePlatformCap = computed(() =>
  platformsMeta.value.find(p => p.platform === selectedTask.value?.platform) || null,
)

const taskLogs = computed(() => {
  if (!selectedTask.value) return []
  const prefix = `[upload #${selectedTask.value.id}]`
  return events.logs.filter(entry => String(entry.message || '').includes(prefix)).slice(-80)
})

const errorHint = computed(() => {
  const code = selectedTask.value?.error_code
  if (!code) return ''
  const key = `uploads.monitor.errorHints.${code}`
  const text = t(key)
  return text === key ? '' : text
})

function openCreateDialog() {
  createVideoId.value = null
  createLocId.value = null
  createOpen.value = true
}

function closeCreateDialog() {
  createOpen.value = false
  if (route.query.video || route.query.localization) {
    const query = { ...route.query }
    delete query.video
    delete query.localization
    router.replace({ path: route.path, query })
  }
}

function onCreated(res) {
  createOpen.value = false
  const list = res?.uploads || (res?.upload ? [res.upload] : [])
  events.mergeRows('uploads', list)
  if (list.length) {
    selectTask(list[0])
    message.success(t('uploads.dialog.createdMsg', { n: list.length }))
  }
}

function handleActionError(e) {
  if (e.status === 409) {
    loadSelected()
    events.refreshQueue('uploads')
    message.warning(t('uploads.conflict'))
  }
  message.error(e.message)
}

async function cancelTask(task) {
  actionBusy.value = true
  try {
    await api.cancelUpload(task)
    message.info(t('uploads.dialog.canceledMsg'))
  } catch (e) {
    handleActionError(e)
  } finally {
    actionBusy.value = false
  }
}

async function deleteTask(task) {
  if (!window.confirm(t('uploads.confirmDelete', { id: task.id, title: task.metadata?.title || task.video?.title }))) return
  actionBusy.value = true
  try {
    await api.deleteUpload(task)
    events.removeLocalUpload(task)
    drafts.delete(task.id)
    if (Number(route.params.taskId) === task.id) backToList()
    message.success(t('uploads.dialog.deletedMsg'))
  } catch (e) {
    handleActionError(e)
  } finally {
    actionBusy.value = false
  }
}

async function retryTask(task, regen = false) {
  actionBusy.value = true
  try {
    const { readiness } = await api.uploadPlatforms()
    const account = readiness[task.platform]
    if (!account?.ready) {
      message.warning(account?.issues?.join(' · ') || t('uploads.dialog.notReadyBadge'))
      return
    }
    const changed = !task.account_revision || task.account_revision !== account.account_revision
    if (changed || ['public', 'scheduled'].includes(task.visibility)) {
      const details = t('uploads.confirmRetry', {
        id: task.id, platform: platformLabel(task.platform), title: task.metadata?.title || task.video?.title,
        visibility: t('uploads.visibilities.' + task.visibility),
        when: task.scheduled_at ? fmtDateTime(task.scheduled_at) + ' (' + timeZone + ')' : '',
      })
      const identity = account.nickname || t('uploads.dialog.accountUnknown')
      const source = t('uploads.account.' + (account.account_source || 'none'))
      const warning = changed ? t('uploads.accountChanged') + '\n' : ''
      if (!window.confirm(warning + identity + ' · ' + source + '\n' + details)) return
    }
    const res = await api.retryUpload(task.id, {
      regenerate_metadata: regen, account_revision: account.account_revision,
      expected_execution_id: task.execution_id, expected_updated_at: task.updated_at,
    })
    if (res?.upload) events.mergeRows('uploads', [res.upload])
    message.success(t('uploads.dialog.retriedMsg'))
  } catch (e) {
    handleActionError(e)
  } finally {
    actionBusy.value = false
  }
}

async function retrySubtitle(task) {
  actionBusy.value = true
  try {
    const res = await api.retryUploadSubtitle(task)
    if (res?.upload) events.mergeRows('uploads', [res.upload])
    message.success(t('uploads.dialog.subtitleRetriedMsg'))
  } catch (e) {
    handleActionError(e)
  } finally {
    actionBusy.value = false
  }
}

function startEditMeta() {
  const u = selectedTask.value
  if (!u) return
  editForm.expected_updated_at = u.updated_at
  editForm.expected_execution_id = u.execution_id
  editForm.title = u.metadata?.title || ''
  editForm.category_id = u.metadata?.category_id || ''
  editForm.category_name = u.metadata?.category_name || ''
  editForm.tagsText = (u.metadata?.tags || []).join(', ')
  editForm.description = u.metadata?.description || ''
  editForm.visibility = u.visibility || 'private'
  editForm.scheduled_at = localDateTime(u.scheduled_at)
  editForm.subtitle_mode = u.subtitle_mode || 'none'
  editingMeta.value = true
}

async function saveEditMeta() {
  const u = selectedTask.value
  if (!u?.can_edit || !activePlatformCap.value?.visibilities.includes(editForm.visibility)) return
  const when = scheduledTime(editForm.visibility, editForm.scheduled_at)
  if (editForm.visibility === 'scheduled' && (!when || Date.parse(when) <= Date.now())) {
    message.error(t('uploads.dialog.futureTime'))
    return
  }
  actionBusy.value = true
  try {
    const tags = editForm.tagsText.split(/[,，]/).map(s => s.trim()).filter(Boolean)
    const res = await api.updateUpload(u.id, {
      expected_updated_at: editForm.expected_updated_at,
      expected_execution_id: editForm.expected_execution_id,
      visibility: editForm.visibility,
      scheduled_at: when,
      subtitle_mode: editForm.subtitle_mode,
      metadata: {
        title: editForm.title.trim(),
        category_id: editForm.category_id,
        category_name: editForm.category_name,
        tags,
        description: editForm.description.trim(),
      },
    })
    if (res?.upload) events.mergeRows('uploads', [res.upload])
    drafts.delete(u.id)
    if (selectedTaskId.value === u.id) editingMeta.value = false
    message.success(t('uploads.dialog.savedMsg'))
  } catch (e) {
    handleActionError(e)
  } finally {
    actionBusy.value = false
  }
}
</script>

<template>
  <div class="mx-auto flex w-full min-w-0 max-w-[1440px] flex-col gap-5 p-3 sm:p-6">
    <!-- Top Header -->
    <header class="flex flex-wrap items-center justify-between gap-4">
      <div>
        <h1 class="text-xl font-semibold text-zinc-100">{{ t('uploads.title') }}</h1>
        <p class="mt-0.5 text-xs text-zinc-400">{{ t('uploads.subtitle') }}</p>
      </div>
      <div class="flex flex-wrap gap-2">
        <AgentReviews v-if="agentEnabled" />
        <button type="button" @click="openCreateDialog"
          class="inline-flex min-h-10 items-center gap-1.5 rounded-xl bg-indigo-500 px-4 text-xs font-medium text-white shadow-lg shadow-indigo-500/20 hover:bg-indigo-400">
          <span>+</span>
          <span>{{ t('uploads.newUpload') }}</span>
        </button>
      </div>
    </header>

    <!-- Master-Detail Split -->
    <div class="flex min-h-0 flex-1 flex-col gap-5 lg:flex-row">
      <!-- Left Queue -->
      <aside :class="{ 'max-lg:hidden': showDetail }" class="flex min-h-0 w-full shrink-0 flex-col gap-3 max-lg:flex-1 lg:w-80 xl:w-96">
        <div class="space-y-2 rounded-xl border border-zinc-800 bg-zinc-900/60 p-3">
          <input v-model="searchQuery" type="search" :placeholder="t('uploads.searchPlaceholder')"
            class="min-h-8 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-xs text-zinc-200 placeholder-zinc-500 focus:border-indigo-500 focus:outline-none" />
          <div class="flex flex-wrap gap-1">
            <button v-for="key in ['all', 'active', 'completed', 'failed']" :key="key" type="button"
              @click="statusFilter = key"
              class="rounded-lg px-2 py-1 text-[11px] font-medium transition-colors"
              :class="statusFilter === key ? 'bg-indigo-500/20 text-indigo-300' : 'text-zinc-400 hover:bg-zinc-800/70 hover:text-zinc-200'">
              {{ t(`uploads.filters.${key}`) }}
            </button>
          </div>
          <div class="flex flex-wrap gap-1 border-t border-zinc-800 pt-2">
            <button v-for="pf in ['all', 'bilibili', 'youtube', 'douyin', 'tiktok']" :key="pf" type="button"
              @click="platformFilter = pf"
              class="rounded-lg px-2 py-0.5 text-[10px] font-medium transition-colors"
              :class="platformFilter === pf ? 'bg-zinc-700 text-zinc-100' : 'text-zinc-500 hover:text-zinc-300'">
              {{ pf === 'all' ? t('platforms.all') : platformLabel(pf) }}
            </button>
          </div>
        </div>

        <QueueStatus kind="uploads" />
        <div v-if="!filteredUploads.length && !events.queues.uploads.loading && !events.queues.uploads.error" class="space-y-2 rounded-xl border border-zinc-800 bg-zinc-900/40 p-6 text-center">
          <div class="text-xs font-medium text-zinc-300">{{ allUploads.length ? t('common.noMatches') : t('uploads.queueEmpty') }}</div>
          <p v-if="!allUploads.length" class="text-[11px] leading-relaxed text-zinc-500">{{ t('uploads.queueEmptyHint') }}</p>
        </div>

        <div v-else ref="listEl" class="space-y-2 overflow-y-auto pr-1 lg:max-h-[calc(100vh-15rem)]">
          <button v-for="u in filteredUploads" :key="u.id" type="button" @click="selectTask(u)"
            class="w-full rounded-xl border p-3 text-left transition-colors"
            :class="selectedTask?.id === u.id ? 'border-indigo-500 bg-indigo-500/10' : 'border-zinc-800 bg-zinc-900/60 hover:border-zinc-700'">
            <div class="flex gap-2.5">
              <div class="vh-media-frame relative h-12 w-20 shrink-0 overflow-hidden rounded-lg bg-zinc-950">
                <img v-if="u.video?.has_thumbnail" :src="`/api/videos/${u.video_id}/thumbnail`" :alt="u.video?.title || ''"
                  loading="lazy" class="h-full w-full object-cover" />
              </div>
              <div class="min-w-0 flex-1 space-y-1">
                <div class="flex items-start justify-between gap-2">
                  <div class="truncate text-xs font-medium text-zinc-100">
                    {{ u.metadata?.title || u.video?.title || `#${u.video_id}` }}
                  </div>
                  <span class="shrink-0 rounded-full px-2 py-0.5 text-[10px] font-medium" :class="statusBadgeClass(u.needs_review ? 'review' : u.status)">
                    {{ u.needs_review ? t('uploads.review') : t(`uploads.status.${u.status}`) }}
                  </span>
                </div>
                <div class="flex flex-wrap items-center gap-1.5 text-[10px]">
                  <PlatformTag :platform="u.platform" />
                  <span class="rounded bg-zinc-800 px-1.5 py-0.5 text-zinc-300">{{ languageLabel(u.language) }}</span>
                  <span class="text-zinc-500">{{ t(`uploads.subtitleModes.${u.subtitle_mode}`) }}</span>
                </div>
                <div v-if="isTaskActive(u)" class="flex items-center justify-between text-[10px] text-zinc-400">
                  <span>{{ t(`uploads.stages.${u.stage}`) }}</span>
                  <span class="font-mono">{{ Math.round((u.progress || 0) * 100) }}%{{ u.speed ? ` · ${u.speed}` : '' }}</span>
                </div>
              </div>
            </div>
            <div v-if="isTaskActive(u)" class="mt-2 h-1 overflow-hidden rounded-full bg-zinc-800">
              <div class="h-full bg-indigo-500 transition-[width] duration-300" :style="{ width: `${Math.round((u.progress || 0) * 100)}%` }"></div>
            </div>
          </button>
        </div>
      </aside>

      <!-- Right Real-time Monitor -->
      <main ref="detailEl" tabindex="-1" :class="{ 'max-lg:hidden': !showDetail }" class="min-w-0 flex-1 space-y-4 outline-none">
        <button v-if="showDetail" type="button" class="text-xs text-indigo-400" @click="backToList">← {{ t('common.backToList') }}</button>
        <div v-if="detailError" role="alert" class="text-sm text-red-400">{{ detailError }}
          <button class="underline" @click="loadSelected">{{ t('common.retry') }}</button>
        </div>
        <div v-else-if="detailLoading">{{ t('common.loading') }}</div>
        <div v-else-if="!selectedTask" class="flex min-h-64 items-center justify-center rounded-xl border border-dashed border-zinc-800 bg-zinc-900/40 p-8 text-xs text-zinc-500">
          {{ t('uploads.selectPrompt') }}
        </div>

        <template v-else>
          <!-- Header Card -->
          <section class="space-y-3 rounded-xl border border-zinc-800 bg-zinc-900/60 p-4">
            <div class="flex flex-wrap items-start justify-between gap-3">
              <div class="min-w-0 space-y-1">
                <div class="flex flex-wrap items-center gap-2">
                  <PlatformTag :platform="selectedTask.platform" />
                  <h2 class="truncate text-base font-semibold text-zinc-100">
                    {{ selectedTask.metadata?.title || selectedTask.video?.title || `Video #${selectedTask.video_id}` }}
                  </h2>
                  <span class="rounded-full px-2.5 py-0.5 text-[11px] font-medium" :class="statusBadgeClass(selectedTask.needs_review ? 'review' : selectedTask.status)">
                    {{ selectedTask.needs_review ? t('uploads.review') : t(`uploads.status.${selectedTask.status}`) }}
                  </span>
                </div>
                <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-zinc-400">
                  <span>{{ languageLabel(selectedTask.language) }}</span>
                  <span>{{ t(`uploads.subtitleModes.${selectedTask.subtitle_mode}`) }}</span>
                  <span>{{ t(`uploads.visibilities.${selectedTask.visibility}`) }}</span>
                  <span class="font-mono text-[11px] text-zinc-500">{{ t(`uploads.engines.${selectedTask.engine}`) }}</span>
                  <span>{{ fmtDateTime(selectedTask.created_at) }}</span>
                </div>
              </div>

              <div class="flex flex-wrap items-center gap-2">
                <a v-if="selectedTask.remote_url" :href="selectedTask.remote_url" target="_blank" rel="noopener"
                  class="rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 text-xs font-medium text-emerald-300 hover:bg-emerald-500/25">
                  {{ t('uploads.actions.openRemote') }} ↗
                </a>
                <button v-if="isTaskActive(selectedTask)" type="button" :disabled="actionBusy || !selectedTask.can_cancel" @click="cancelTask(selectedTask)"
                  class="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-xs text-amber-300 hover:bg-amber-500/20 disabled:opacity-40">
                  {{ t('uploads.actions.cancel') }}
                </button>
                <template v-else>
                  <button v-if="selectedTask.can_retry_subtitle" type="button" :disabled="actionBusy" @click="retrySubtitle(selectedTask)"
                    class="rounded-lg border border-fuchsia-500/40 bg-fuchsia-500/15 px-3 py-1.5 text-xs text-fuchsia-300 hover:bg-fuchsia-500/25 disabled:opacity-40">
                    {{ t('uploads.actions.retrySubtitle') }}
                  </button>
                  <button v-if="selectedTask.can_retry && !editingMeta" type="button" :disabled="actionBusy" @click="retryTask(selectedTask, false)"
                    class="rounded-lg border border-indigo-500/40 bg-indigo-500/15 px-3 py-1.5 text-xs text-indigo-300 hover:bg-indigo-500/25 disabled:opacity-40">
                    {{ t('uploads.actions.retry') }}
                  </button>
                  <button v-if="selectedTask.can_retry && !editingMeta" type="button" :disabled="actionBusy" @click="retryTask(selectedTask, true)"
                    class="rounded-lg border border-zinc-700 px-3 py-1.5 text-xs text-zinc-300 hover:border-indigo-500/60 hover:text-indigo-300 disabled:opacity-40">
                    {{ t('uploads.actions.regenRetry') }}
                  </button>
                  <button type="button" :disabled="actionBusy || selectedTask.subtitle_status === 'pending'" @click="deleteTask(selectedTask)"
                    class="rounded-lg border border-red-500/40 px-3 py-1.5 text-xs text-red-300 hover:bg-red-500/15 disabled:opacity-40">
                    {{ t('uploads.actions.delete') }}
                  </button>
                </template>
              </div>
            </div>

            <div class="space-y-1 break-words border-t border-zinc-800 pt-3 text-xs text-zinc-300">
              <div>#{{ selectedTask.id }} · {{ t('uploads.dialog.videoLabel') }} #{{ selectedTask.video_id }}
                <span v-if="selectedTask.localization_task_id"> · {{ t('localization.workbenchTitle') }} #{{ selectedTask.localization_task_id }}</span>
              </div>
              <div v-if="selectedTask.submission_state">
                {{ t('uploads.receipt.' + selectedTask.submission_state) }}
                <span v-if="selectedTask.remote_id"> · {{ selectedTask.remote_id }}</span>
                <span v-if="selectedTask.subtitle_status && selectedTask.subtitle_status !== 'none'"> · {{ t('uploads.subtitleStatus.' + selectedTask.subtitle_status) }}</span>
              </div>
              <div v-if="selectedTask.visibility === 'scheduled'">
                {{ t('uploads.requestedTime') }} {{ fmtDateTime(selectedTask.scheduled_at) }} ({{ timeZone }}) ·
                {{ t(selectedTask.schedule_verified ? 'uploads.scheduleVerified' : 'uploads.schedulePending') }}
              </div>
              <p v-if="selectedTask.needs_review" class="text-amber-300">{{ t('uploads.reviewHint') }}</p>
            </div>

            <!-- Errors & Actionable Recovery -->
            <div v-if="selectedTask.error" class="space-y-2 rounded-lg border border-red-500/40 bg-red-500/10 px-3.5 py-2.5 text-xs text-red-300">
              <div class="font-medium">{{ selectedTask.error }}</div>
              <div v-if="errorHint" class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-red-200/90">
                <span>{{ errorHint }}</span>
                <router-link v-if="['cookies_missing', 'cookies_expired', 'captcha_required', 'playwright_missing'].includes(selectedTask.error_code)"
                  to="/settings" class="shrink-0 font-medium text-indigo-300 hover:underline">
                  {{ t('uploads.actions.goSettings') }}
                </router-link>
              </div>
            </div>

            <!-- Warnings -->
            <div v-if="selectedTask.warnings?.length" class="space-y-1 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3.5 py-2 text-xs text-amber-300">
              <div class="font-medium text-[11px]">{{ t('uploads.monitor.warningsTitle') }}</div>
              <ul class="list-disc pl-4 space-y-0.5 text-[11px]">
                <li v-for="(w, i) in selectedTask.warnings" :key="i">{{ w }}</li>
              </ul>
            </div>
          </section>

          <!-- Pipeline Stage Stepper -->
          <section class="space-y-3 rounded-xl border border-zinc-800 bg-zinc-900/60 p-4">
            <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
              <span class="font-medium text-zinc-200">{{ t('uploads.monitor.pipelineTitle') }}</span>
              <div class="flex items-center gap-3 font-mono text-[11px] text-zinc-400">
                <span v-if="selectedTask.bytes_total > 0">
                  {{ fmtSize(selectedTask.bytes_uploaded) }} / {{ fmtSize(selectedTask.bytes_total) }}
                </span>
                <span v-if="selectedTask.speed">{{ selectedTask.speed }}</span>
                <span v-if="selectedTask.eta">ETA {{ selectedTask.eta }}</span>
                <span>{{ Math.round((selectedTask.progress || 0) * 100) }}%</span>
              </div>
            </div>
            <div class="grid gap-2 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4">
              <div v-for="(stage, idx) in (selectedTask.stage_plan || [])" :key="stage"
                class="flex flex-col gap-1 rounded-xl border px-3 py-2.5 text-left"
                :class="stepCardClass(stepState(selectedTask, stage))">
                <div class="flex items-center justify-between text-[11px]">
                  <span class="font-mono opacity-75">0{{ idx + 1 }}</span>
                  <span>{{ t(`uploads.stepStates.${stepState(selectedTask, stage)}`) }}</span>
                </div>
                <div class="text-xs font-medium">{{ t(`uploads.stages.${stage}`) }}</div>
                <div v-if="selectedTask.steps?.[stage]?.progress != null && stepState(selectedTask, stage) === 'running'"
                  class="mt-0.5 h-1 overflow-hidden rounded-full bg-black/30">
                  <div class="h-full bg-current transition-[width] duration-300"
                    :style="{ width: `${Math.round((selectedTask.steps[stage].progress || 0) * 100)}%` }"></div>
                </div>
              </div>
            </div>
          </section>

          <!-- Metadata & Inline Editor -->
          <section class="space-y-3 rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 text-xs">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <span class="font-medium text-zinc-200">{{ t('uploads.monitor.metadataTitle') }}</span>
                <span v-if="selectedTask.metadata?.llm_provider" class="rounded-full bg-fuchsia-500/15 px-2 py-0.5 text-[10px] text-fuchsia-300">
                  {{ t('uploads.monitor.llmGeneratedBy') }} · {{ selectedTask.metadata.llm_provider }} / {{ selectedTask.metadata.llm_model }}
                </span>
              </div>
              <button v-if="selectedTask.can_edit && activePlatformCap && !editingMeta" type="button" @click="startEditMeta"
                class="rounded-lg border border-zinc-700 px-2.5 py-1 text-[11px] text-zinc-300 hover:border-indigo-500/60 hover:text-indigo-300">
                {{ t('uploads.actions.editToggle') }}
              </button>
            </div>

            <div v-if="editingMeta && selectedTask.can_edit" class="space-y-3">
              <label class="block space-y-1">
                <span class="text-zinc-400">{{ t('uploads.monitor.titleLabel') }}</span>
                <input v-model="editForm.title"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200" />
              </label>
              <div class="grid gap-3 sm:grid-cols-3">
                <label class="space-y-1">
                  <span class="text-zinc-400">{{ t('uploads.monitor.categoryLabel') }}</span>
                  <select v-model="editForm.category_id"
                    @change="editForm.category_name = (activePlatformCap?.categories || []).find(c => c.id === editForm.category_id)?.name || ''"
                    class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200">
                    <option v-for="cat in (activePlatformCap?.categories || [])" :key="cat.id" :value="cat.id">
                      {{ isZh ? (cat.name_zh || cat.name) : (cat.name_en || cat.name) }}
                    </option>
                  </select>
                </label>
                <label class="space-y-1">
                  <span class="text-zinc-400">{{ t('uploads.monitor.visibilityLabel') }}</span>
                  <select v-model="editForm.visibility"
                    class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200">
                    <option v-if="!activePlatformCap?.visibilities.includes(editForm.visibility)" :value="editForm.visibility" disabled>{{ t('uploads.unavailableVisibility') }}</option>
                    <option v-for="vis in (activePlatformCap?.visibilities || ['private'])" :key="vis" :value="vis">
                      {{ t(`uploads.visibilities.${vis}`) }}
                    </option>
                  </select>
                </label>
                <label class="space-y-1">
                  <span class="text-zinc-400">{{ t('uploads.dialog.subtitleModeLabel') }}</span>
                  <select v-model="editForm.subtitle_mode"
                    class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200">
                    <option v-for="mode in (activePlatformCap?.subtitle_modes || ['none'])" :key="mode" :value="mode">
                      {{ t(`uploads.subtitleModes.${mode}`) }}
                    </option>
                  </select>
                </label>
              </div>
              <label v-if="editForm.visibility === 'scheduled'" class="block space-y-1">
                <span class="text-zinc-400">{{ t('uploads.dialog.futurePublic') }} ({{ timeZone }})</span>
                <input v-model="editForm.scheduled_at" type="datetime-local"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200" />
              </label>
              <label class="block space-y-1">
                <span class="text-zinc-400">{{ t('uploads.monitor.tagsLabel') }}</span>
                <input v-model="editForm.tagsText"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200" />
              </label>
              <label class="block space-y-1">
                <span class="text-zinc-400">{{ t('uploads.monitor.descLabel') }}</span>
                <textarea v-model="editForm.description" rows="3"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200"></textarea>
              </label>
              <div class="flex justify-end gap-2">
                <button type="button" @click="discardMeta"
                  class="rounded-lg border border-zinc-700 px-3 py-1 text-zinc-300">
                  {{ t('optionsDialog.cancel') }}
                </button>
                <button type="button" :disabled="actionBusy || !activePlatformCap?.visibilities.includes(editForm.visibility)" @click="saveEditMeta"
                  class="rounded-lg bg-indigo-500 px-3 py-1 font-medium text-white hover:bg-indigo-400 disabled:opacity-40">
                  {{ t('uploads.actions.saveChanges') }}
                </button>
              </div>
            </div>

            <dl v-else class="grid gap-3 sm:grid-cols-2">
              <div>
                <dt class="text-[11px] text-zinc-500">{{ t('uploads.monitor.titleLabel') }}</dt>
                <dd class="mt-0.5 text-zinc-200">{{ selectedTask.metadata?.title || '—' }}</dd>
              </div>
              <div>
                <dt class="text-[11px] text-zinc-500">{{ t('uploads.monitor.categoryLabel') }}</dt>
                <dd class="mt-0.5 text-zinc-200">{{ selectedTask.metadata?.category_name || selectedTask.metadata?.category_id || '—' }}</dd>
              </div>
              <div class="sm:col-span-2">
                <dt class="text-[11px] text-zinc-500">{{ t('uploads.monitor.tagsLabel') }}</dt>
                <dd class="mt-1 flex flex-wrap gap-1">
                  <span v-for="tag in (selectedTask.metadata?.tags || [])" :key="tag"
                    class="rounded-full bg-zinc-800 px-2 py-0.5 text-[11px] text-zinc-300">
                    #{{ tag }}
                  </span>
                  <span v-if="!(selectedTask.metadata?.tags || []).length" class="text-zinc-500">—</span>
                </dd>
              </div>
              <div class="sm:col-span-2">
                <dt class="text-[11px] text-zinc-500">{{ t('uploads.monitor.descLabel') }}</dt>
                <dd class="mt-0.5 whitespace-pre-wrap rounded-lg bg-zinc-950/60 p-2.5 text-zinc-300">
                  {{ selectedTask.metadata?.description || '—' }}
                </dd>
              </div>
            </dl>
          </section>

          <!-- Playwright Step Screenshots -->
          <section class="space-y-3 rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 text-xs">
            <div class="font-medium text-zinc-200">{{ t('uploads.monitor.screenshotsTitle') }}</div>
            <div v-if="!selectedTask.screenshots?.length" class="text-[11px] text-zinc-500">
              {{ t('uploads.monitor.noScreenshots') }}
            </div>
            <div v-else class="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <button v-for="shot in selectedTask.screenshots" :key="shot.filename" type="button"
                @click="lightboxImg = shot"
                class="group overflow-hidden rounded-xl border border-zinc-800 bg-zinc-950 text-left hover:border-indigo-500/60">
                <img :src="shot.url" :alt="shot.label" loading="lazy"
                  class="aspect-video w-full object-cover transition-transform duration-200 group-hover:scale-[1.02]" />
                <div class="flex items-center justify-between gap-2 px-2.5 py-1.5 text-[10px]">
                  <span class="truncate text-zinc-300">{{ shot.label || shot.stage }}</span>
                  <span class="shrink-0 font-mono text-zinc-500">{{ fmtDateTime(shot.ts) }}</span>
                </div>
              </button>
            </div>
          </section>

          <!-- Scoped Real-Time Logs -->
          <section class="space-y-2 rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 text-xs">
            <div class="font-medium text-zinc-200">{{ t('uploads.monitor.logsTitle') }}</div>
            <div v-if="!taskLogs.length" class="text-[11px] text-zinc-500">{{ t('uploads.monitor.noLogs') }}</div>
            <div v-else class="max-h-52 space-y-1 overflow-y-auto rounded-lg bg-zinc-950/80 p-2.5 font-mono text-[11px]">
              <div v-for="(entry, i) in taskLogs" :key="i" class="flex gap-2">
                <span class="shrink-0 text-zinc-500">{{ fmtTime(entry.ts) }}</span>
                <span :class="entry.level === 'ERROR' ? 'text-red-400' : entry.level === 'WARNING' ? 'text-amber-300' : 'text-zinc-300'">
                  {{ entry.message }}
                </span>
              </div>
            </div>
          </section>
        </template>
      </main>
    </div>

    <UploadCreateDialog
      :open="createOpen"
      :initial-video-id="createVideoId"
      :initial-localization-id="createLocId"
      @close="closeCreateDialog"
      @created="onCreated"
    />

    <!-- Screenshot Lightbox -->
    <div v-if="lightboxImg" class="fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4" @click.self="lightboxImg = null">
      <div class="max-w-5xl space-y-2 rounded-2xl border border-zinc-700 bg-zinc-900 p-3 shadow-2xl">
        <div class="flex items-center justify-between text-xs">
          <span class="font-medium text-zinc-200">{{ lightboxImg.label || lightboxImg.stage }}</span>
          <button type="button" @click="lightboxImg = null" class="px-2 py-0.5 text-zinc-400 hover:text-zinc-200">✕</button>
        </div>
        <img :src="lightboxImg.url" :alt="lightboxImg.label" class="max-h-[80vh] w-auto rounded-lg" />
      </div>
    </div>
  </div>
</template>
