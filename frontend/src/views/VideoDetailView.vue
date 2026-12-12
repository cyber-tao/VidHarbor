<script setup>
import { computed, onMounted, onUnmounted, ref, watch, nextTick } from 'vue'
import { useMessage } from 'naive-ui'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api.js'
import { fmtCount, fmtDateTime, fmtDuration, fmtSize, fmtDate, languageLabel } from '../format.js'
import { t } from '../i18n.js'
import { useEvents } from '../stores.js'
import PlatformTag from '../components/PlatformTag.vue'

const route = useRoute()
const router = useRouter()
const message = useMessage()
const video = ref(null)
const loadError = ref('')
const cleanupError = ref('')
const localizationError = ref('')
const subContent = ref(null)
const subTitle = ref('')
const deleting = ref(false)
const videoEl = ref(null)
const activeSubId = ref(0)
const subtitleDialog = ref(null)
const activeVersion = ref('')
const localizations = ref([])
const removedTaskIds = new Set()
const events = useEvents()
let pendingSeek = null
let pollTimer
let loadVersion = 0

async function load() {
  const version = ++loadVersion
  const id = route.params.id
  video.value = null
  loadError.value = cleanupError.value = localizationError.value = ''
  localizations.value = []
  removedTaskIds.clear()
  activeVersion.value = ''
  activeSubId.value = 0
  pendingSeek = null
  try {
    const entry = await api.video(id)
    if (version !== loadVersion) return
    video.value = entry
    await refreshLocalizations()
    await nextTick()
    applySubtitles()
  } catch (e) {
    if (version === loadVersion) loadError.value = e.status === 404 ? t('common.removed') : e.message
  }
}
onMounted(() => {
  load()
  pollTimer = window.setInterval(() => {
    if (!events.connected) refreshLocalizations()
  }, 4000)
})
onUnmounted(() => {
  loadVersion++
  window.clearInterval(pollTimer)
})
watch(() => route.params.id, load)

function mergeTask(task) {
  if (task.video_id !== video.value?.id) return
  if (task.deleted) {
    removeTask(task)
    return
  }
  if (removedTaskIds.has(task.id)) return
  const existing = localizations.value.find(row => row.id === task.id)
  if (existing && existing.updated_at >= task.updated_at) return
  localizations.value = [task, ...localizations.value.filter(row => row.id !== task.id)]
    .sort((a, b) => b.id - a.id)
}

function removeTask(task) {
  if (task.video_id !== video.value?.id) return
  removedTaskIds.add(task.id)
  if (activeVersion.value === String(task.id)) changeVersion('')
  localizations.value = localizations.value.filter(row => row.id !== task.id)
}

async function refreshLocalizations() {
  const id = video.value?.id
  if (!id) return
  const version = loadVersion
  const existing = localizations.value
  try {
    const data = await api.localizations(id)
    if (version !== loadVersion) return
    localizationError.value = ''
    const currentIds = new Set(data.tasks.map(task => task.id))
    for (const task of existing) {
      if (!currentIds.has(task.id)) removeTask(task)
    }
    for (const task of data.tasks) mergeTask(task)
  } catch (e) { if (version === loadVersion) localizationError.value = e.message }
}
watch(() => events.latestLocalization, task => { if (task) mergeTask(task) })
watch(() => events.connected, connected => { if (connected) refreshLocalizations() })

const versions = computed(() => localizations.value.filter(task => task.mp4_url))
const groupedBatches = computed(() => {
  const byBatch = new Map()
  for (const task of localizations.value) {
    if (!byBatch.has(task.batch_id)) {
      byBatch.set(task.batch_id, {
        id: task.batch_id,
        mode: task.mode,
        interpret_provider: task.interpret_provider,
        created_at: task.created_at,
        tasks: [],
      })
    }
    byBatch.get(task.batch_id).tasks.push(task)
  }
  return Array.from(byBatch.values())
})
const activeDub = computed(() => versions.value.find(task => String(task.id) === activeVersion.value))
const playerSrc = computed(() => activeDub.value?.mp4_url || '/api/videos/' + video.value?.id + '/file')
const subList = computed(() => {
  const original = (video.value?.subtitles ?? []).map(s => ({
    ...s, label: languageLabel(s.lang) + (s.auto_generated ? t('videoDetail.autoTag') : ''),
    vtt_url: '/api/videos/' + video.value.id + '/subtitles/' + s.id + '/vtt',
    srt_url: '/api/videos/' + video.value.id + '/subtitles/' + s.id,
  }))
  const generated = []
  const sourceBatches = new Set()
  for (const task of localizations.value) {
    if (!task.vtt_url) continue
    generated.push({ id: 'generated-' + task.id, lang: task.language, label: versionLabel(task),
      srt_url: task.srt_url, vtt_url: task.vtt_url })
    if (task.source_vtt_url && !sourceBatches.has(task.batch_id)) {
      sourceBatches.add(task.batch_id)
      generated.push({ id: 'recognized-' + task.batch_id, lang: task.source_language || 'und',
        label: languageLabel(task.source_language) + ' · ' + t('localization.originalSrt'),
        srt_url: task.source_srt_url, vtt_url: task.source_vtt_url })
    }
  }
  return [...original, ...generated]
})
watch(subList, list => {
  if (activeSubId.value && !list.some(subtitle => subtitle.id === activeSubId.value)) activeSubId.value = 0
  applySubtitles()
}, { flush: 'post' })

function versionLabel(task) {
  const modeKey = task.mode === 'interpret' && task.interpret_provider === 'volc'
    ? 'localization.volcStyle' : 'localization.modes.' + task.mode
  const label = languageLabel(task.language) + ' · ' + t(modeKey)
  const alternatives = localizations.value.filter(other => other.vtt_url && other.mode === task.mode
    && other.language === task.language && other.interpret_provider === task.interpret_provider)
  return alternatives.length > 1 ? label + ' · ' + fmtDateTime(task.created_at) : label
}

function selectVersion(event) {
  changeVersion(event.target.value)
}

async function previewLocalization(task) {
  if (!videoEl.value) return
  const version = task.mp4_url ? String(task.id) : ''
  if (version !== activeVersion.value) changeVersion(version)
  if (task.vtt_url) activeSubId.value = 'generated-' + task.id
  await nextTick()
  applySubtitles()
  videoEl.value?.scrollIntoView({ block: 'nearest' })
  videoEl.value?.focus({ preventScroll: true })
}

function changeVersion(option) {
  const el = videoEl.value
  const playback = pendingSeek || (el && { time: el.currentTime, playing: !el.paused, rate: el.playbackRate })
  activeVersion.value = option
  pendingSeek = playback && { ...playback, src: playerSrc.value }
  if (option) activeSubId.value = 'generated-' + option
  applySubtitles()
}

function restorePlayback() {
  const el = videoEl.value
  if (pendingSeek && new URL(pendingSeek.src, window.location.href).href === el.currentSrc) {
    const { time, playing, rate } = pendingSeek
    pendingSeek = null
    el.currentTime = Math.min(time, el.duration || time)
    el.playbackRate = rate
    if (playing) el.play().catch(() => {})
  }
  applySubtitles()
}

function applySubtitles() {
  const el = videoEl.value
  if (!el) return
  const externalTracks = Array.from(el.querySelectorAll('track'), element => element.track)
  if (activeDub.value?.fallback_ranges?.length) {
    // The downloaded MP4 also carries subtitles for the original-dialogue intervals.
    for (const track of Array.from(el.textTracks)) {
      if (!externalTracks.includes(track) && ['subtitles', 'captions', 'forced'].includes(track.kind)) {
        track.mode = 'disabled'
      }
    }
  }
  externalTracks.forEach((track, i) => {
    const sub = subList.value[i]
    track.mode = sub && sub.id === activeSubId.value ? 'showing' : 'disabled'
  })
}
watch(videoEl, (el, _, onCleanup) => {
  if (!el) return
  el.textTracks.addEventListener('addtrack', applySubtitles)
  onCleanup(() => el.textTracks.removeEventListener('addtrack', applySubtitles))
})
async function selectSub(s) {
  activeSubId.value = activeSubId.value === s.id ? 0 : s.id
  applySubtitles()
}

async function copyPath() {
  const text = video.value?.absolute_path || ''
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    message.success(t('videoDetail.pathCopied'))
  } catch {
    const ta = document.createElement('textarea')
    ta.value = text
    document.body.appendChild(ta)
    ta.select()
    const copied = document.execCommand('copy')
    ta.remove()
    if (copied) message.success(t('videoDetail.pathCopied'))
    else message.error(t('settings.copyFailed'))
  }
}

function gotoTag(tag) {
  router.push({ path: '/library', query: { tag } })
}

async function viewSubtitle(s) {
  subTitle.value = s.label
  subContent.value = t('videoDetail.loading')
  if (!subtitleDialog.value.open) subtitleDialog.value.showModal()
  try {
    const res = await fetch(s.srt_url)
    if (!res.ok) throw new Error(String(res.status))
    subContent.value = await res.text()
  } catch (e) {
    subContent.value = t('videoDetail.loadFailed') + e.message
  }
}

async function onDelete() {
  if (!window.confirm(t('videoDetail.confirmDelete', { title: video.value.title.slice(0, 40) }))) return
  const target = video.value
  deleting.value = true
  try {
    videoEl.value?.pause()
    videoEl.value?.removeAttribute('src')
    videoEl.value?.load()
    const result = await api.deleteVideo(target)
    if (video.value !== target) return
    if (result.files_failed) {
      if (videoEl.value) videoEl.value.src = playerSrc.value
      cleanupError.value = t('common.filesFailed', { n: result.files_failed })
      return
    }
    message.success(t('videoDetail.deletedMsg'))
    router.push('/library')
  } catch (e) {
    if (video.value !== target) return
    if (videoEl.value) videoEl.value.src = playerSrc.value
    message.error(e.message)
  } finally {
    deleting.value = false
  }
}

function openSource() { window.open(video.value.url, '_blank') }

const codecLabel = computed(() => {
  const v = video.value?.vcodec || ''
  if (v.includes('hevc') || v.includes('h265')) return 'H.265'
  if (v.includes('avc') || v.includes('h264')) return 'H.264'
  return v || '—'
})
</script>

<template>
  <div class="mx-auto w-full min-w-0 max-w-5xl space-y-5 p-3 sm:p-6">
    <div class="flex items-center gap-3">
      <button @click="router.back()"
        class="flex items-center gap-1 text-xs text-zinc-400 hover:text-zinc-200">
        <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 18l-6-6 6-6" /></svg>
        {{ t('videoDetail.back') }}
      </button>
      <PlatformTag v-if="video" :platform="video.platform" />
    </div>

    <div v-if="loadError" role="alert" class="space-x-3 text-sm text-red-400">
      {{ loadError }} <button class="underline" @click="load">{{ t('common.retry') }}</button>
      <router-link class="text-indigo-400" to="/library">{{ t('library.title') }}</router-link>
    </div>
    <div v-else-if="!video" class="py-24 text-center text-sm text-zinc-600">{{ t('videoDetail.loading') }}</div>

    <template v-else>
      <p v-if="cleanupError" role="alert" class="text-sm text-amber-300">
        {{ cleanupError }} <button class="underline" :disabled="deleting" @click="onDelete">{{ t('common.retry') }}</button>
      </p>
      <!-- Player -->
      <div class="overflow-hidden rounded-xl border border-zinc-800 bg-black">
        <video v-if="video.file_exists" ref="videoEl" controls :src="playerSrc"
          :poster="`/api/videos/${video.id}/thumbnail`" class="aspect-video w-full"
          @loadedmetadata="restorePlayback">
          <track v-for="s in subList" :key="s.id"
            :src="s.vtt_url" :srclang="s.lang" :label="s.label"
            kind="subtitles" />
          {{ t('videoDetail.browserNoVideo') }}
        </video>
        <div v-else class="flex aspect-video items-center justify-center text-sm text-red-400">
          {{ t('videoDetail.fileMissing') }}
          <button class="ml-2 underline" @click="load">{{ t('common.retry') }}</button>
        </div>
      </div>

      <label v-if="video.file_exists && versions.length" class="flex flex-wrap items-center gap-3 text-sm text-zinc-400">
        {{ t('localization.audioVersion') }}
        <select :value="activeVersion" @change="selectVersion"
          class="max-w-full rounded-lg border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-200">
          <option value="">{{ t('localization.originalAudio') }}</option>
          <option v-for="task in versions" :key="task.id" :value="String(task.id)">
            {{ versionLabel(task) }} · {{ t('localization.generatedAudio') }}
          </option>
        </select>
      </label>

      <div class="grid gap-4 lg:grid-cols-3">
        <!-- Info -->
        <div class="min-w-0 space-y-4 lg:col-span-2">
          <div>
            <h1 class="text-lg font-semibold leading-7">{{ video.title }}</h1>
            <div class="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-zinc-500">
              <span>{{ video.uploader || t('videoDetail.unknownAuthor') }}</span>
              <span v-if="video.upload_date">📅 {{ fmtDate(video.upload_date) }}</span>
              <span>⏱ {{ fmtDuration(video.duration) }}</span>
              <span v-if="video.view_count">▶ {{ t('videoDetail.viewsSuffix', { n: fmtCount(video.view_count) }) }}</span>
              <span v-if="video.like_count">♥ {{ fmtCount(video.like_count) }}</span>
              <span class="rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-[10px] text-zinc-400">
                {{ codecLabel }}{{ video.height ? ` · ${video.height}p` : '' }}
              </span>
            </div>
          </div>

          <div v-if="video.tags?.length" class="flex flex-wrap gap-1.5">
            <button v-for="tagName in video.tags" :key="tagName" @click="gotoTag(tagName)"
              class="rounded-full bg-zinc-800/80 px-2.5 py-0.5 text-[11px] text-zinc-400 transition-colors hover:bg-emerald-500/15 hover:text-emerald-300">
              #{{ tagName }}</button>
          </div>

          <div v-if="video.description" class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-4">
            <div class="mb-2 text-xs font-medium text-zinc-400">{{ t('videoDetail.description') }}</div>
            <div class="max-h-64 overflow-y-auto whitespace-pre-wrap text-[13px] leading-6 text-zinc-300">{{ video.description }}</div>
          </div>

          <!-- Compact Localization Summary Card linking to top-level Workbench -->
          <section class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h2 class="text-sm font-medium text-zinc-200">{{ t('localization.summaryCard.title') }}</h2>
              <div class="flex flex-wrap items-center gap-2">
                <router-link :to="`/localizations?video=${video.id}`"
                  class="rounded-lg bg-indigo-500 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-400">
                  {{ t('localization.summaryCard.createNew') }}
                </router-link>
                <router-link to="/localizations"
                  class="rounded-lg border border-zinc-700 px-2.5 py-1.5 text-xs text-zinc-300 hover:border-zinc-500">
                  {{ t('localization.summaryCard.goWorkbench') }}
                </router-link>
              </div>
            </div>
            <p v-if="localizationError" role="alert" class="text-xs text-amber-300">
              {{ localizationError }} <button class="underline" @click="refreshLocalizations">{{ t('common.retry') }}</button>
            </p>
            <p v-else-if="!groupedBatches.length" class="text-xs text-zinc-400">
              {{ t('localization.summaryCard.noBatches') }}
            </p>
            <div v-else class="space-y-2">
              <div v-for="batch in groupedBatches" :key="batch.id"
                class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-zinc-800 bg-zinc-950/50 px-3 py-2 text-xs">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-medium text-zinc-300">
                    {{ batch.mode === 'interpret' && batch.interpret_provider === 'volc' ? t('localization.volcStyle') : t(`localization.modes.${batch.mode}`) }}
                  </span>
                  <span v-for="task in batch.tasks" :key="task.id"
                    class="inline-flex items-center gap-1 rounded bg-zinc-800 px-2 py-0.5 text-[11px] text-zinc-300">
                    <span class="h-1.5 w-1.5 rounded-full"
                      :class="task.status === 'completed' ? 'bg-emerald-400' : task.status === 'failed' ? 'bg-red-400' : 'bg-indigo-400'">
                    </span>
                    {{ languageLabel(task.language) }}
                    <button v-if="task.mp4_url" type="button" @click="previewLocalization(task)"
                      class="ml-1 text-indigo-400 hover:underline">
                      ▶
                    </button>
                  </span>
                </div>
                <router-link :to="`/localizations/${batch.id}`" class="text-indigo-400 hover:underline">
                  {{ t('localization.summaryCard.openBatch') }}
                </router-link>
              </div>
            </div>
          </section>
        </div>

        <!-- Metadata & Subtitles -->
        <div class="min-w-0 space-y-4">
          <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-4">
            <div class="mb-2 text-xs font-medium text-zinc-400">{{ t('videoDetail.techInfo') }}</div>
            <dl class="space-y-1.5 text-xs">
              <div class="flex justify-between gap-2"><dt class="text-zinc-500">{{ t('videoDetail.resolution') }}</dt><dd class="font-mono text-zinc-300">{{ video.width }}×{{ video.height }}{{ video.fps ? ` @ ${video.fps}fps` : '' }}</dd></div>
              <div class="flex justify-between gap-2"><dt class="text-zinc-500">{{ t('videoDetail.codec') }}</dt><dd class="font-mono text-zinc-300">{{ video.vcodec || '—' }} / {{ video.acodec || '—' }}</dd></div>
              <div class="flex justify-between gap-2"><dt class="text-zinc-500">{{ t('videoDetail.fileSize') }}</dt><dd class="font-mono text-zinc-300">{{ fmtSize(video.file_size) }}</dd></div>
              <div class="flex justify-between gap-2"><dt class="text-zinc-500">{{ t('videoDetail.createdAt') }}</dt><dd class="text-zinc-300">{{ fmtDateTime(video.created_at) }}</dd></div>
            </dl>
            <div class="mt-2.5">
              <div class="mb-1 text-[11px] text-zinc-500">{{ t('videoDetail.storagePath') }}</div>
              <div class="flex gap-1.5">
                <input readonly :value="video.absolute_path || video.video_path"
                  class="min-w-0 flex-1 rounded-lg border border-zinc-800 bg-zinc-950 px-2 py-1.5 font-mono text-[11px] text-zinc-400 outline-none" />
                <button @click="copyPath" :title="t('videoDetail.copyTitle')"
                  class="shrink-0 rounded-lg border border-zinc-700 px-2.5 py-1.5 text-[11px] text-zinc-300 hover:border-indigo-500/60 hover:text-indigo-300">
                  {{ t('videoDetail.copyBtn') }}
                </button>
              </div>
            </div>
            <div class="mt-3 flex flex-wrap gap-2">
              <router-link :to="{ path: '/uploads', query: { video: video.id, ...(activeDub ? { localization: activeDub.id } : {}) } }"
                class="flex-1 rounded-lg border border-indigo-500/50 bg-indigo-500/15 px-2 py-1.5 text-center text-[11px] font-medium text-indigo-300 hover:bg-indigo-500/25">
                {{ t('uploads.uploadToPlatform') }}
              </router-link>
              <button @click="openSource" class="flex-1 rounded-lg border border-zinc-700 px-2 py-1.5 text-[11px] text-zinc-300 hover:border-indigo-500/60 hover:text-indigo-300">{{ t('videoDetail.openSource') }}</button>
              <button :disabled="deleting" @click="onDelete" class="flex-1 rounded-lg border border-red-500/40 px-2 py-1.5 text-[11px] text-red-400 hover:bg-red-500/10 disabled:opacity-40">
                {{ deleting ? t('videoDetail.deleting') : t('videoDetail.deleteVideo') }}
              </button>
            </div>
          </div>

          <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-4">
            <div class="mb-2 text-xs font-medium text-zinc-400">{{ t('videoDetail.subtitlesTitle', { n: subList.length }) }}</div>
            <div v-if="!subList.length" class="text-[11px] text-zinc-600">{{ t('videoDetail.noSubtitles') }}</div>
            <div v-else class="space-y-1.5">
              <button @click="selectSub({ id: 0 })"
                class="flex w-full items-center justify-between rounded-lg border px-3 py-2 text-xs transition-colors"
                :class="activeSubId === 0
                  ? 'border-emerald-500/60 bg-emerald-500/10 text-emerald-300'
                  : 'border-zinc-800 text-zinc-300 hover:border-zinc-600'">
                <span>{{ t('videoDetail.disableSub') }}</span>
                <span class="text-[10px] text-zinc-500">{{ activeSubId === 0 ? t('videoDetail.currentSub') : '' }}</span>
              </button>
              <div v-for="s in subList" :key="s.id" class="flex items-center gap-2">
                <button type="button" @click="selectSub(s)" :aria-pressed="activeSubId === s.id"
                  class="flex min-w-0 flex-1 items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs transition-colors"
                  :class="activeSubId === s.id
                    ? 'border-emerald-500/60 bg-emerald-500/10 text-emerald-300'
                    : 'border-zinc-800 text-zinc-300 hover:border-zinc-600'">
                  <span class="text-left">{{ s.label }}</span>
                  <span v-if="activeSubId === s.id" class="shrink-0 text-[10px] text-zinc-500">{{ t('videoDetail.playingSub') }}</span>
                </button>
                <button type="button" @click="viewSubtitle(s)" class="shrink-0 py-2 text-xs text-indigo-400 hover:text-indigo-300">
                  {{ t('videoDetail.viewSub') }}
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- Subtitle Modal -->
      <dialog ref="subtitleDialog" aria-labelledby="subtitle-dialog-title"
        class="w-[calc(100%-2rem)] max-w-3xl overflow-hidden rounded-xl border border-zinc-700 bg-zinc-900 text-zinc-200 backdrop:bg-black/70">
        <div class="flex max-h-[75vh] flex-col">
          <div class="flex items-center justify-between border-b border-zinc-800 px-4 py-2.5">
            <span id="subtitle-dialog-title" class="text-sm font-medium">{{ t('videoDetail.subModalPrefix') }}{{ subTitle }}</span>
            <form method="dialog">
              <button type="submit" class="px-2 py-1 text-zinc-400 hover:text-zinc-200">{{ t('localization.closeForm') }}</button>
            </form>
          </div>
          <pre class="overflow-y-auto p-4 font-mono text-xs leading-5 text-zinc-300">{{ subContent }}</pre>
        </div>
      </dialog>
    </template>
  </div>
</template>
