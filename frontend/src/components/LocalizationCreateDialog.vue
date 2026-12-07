<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { api } from '../api.js'
import { fmtDuration, languageLabel, platformLabel } from '../format.js'
import { isZh as zh, t } from '../i18n.js'

const props = defineProps({
  open: Boolean,
  initialVideoId: { type: [Number, String, null], default: null },
  activeBatches: { type: Array, default: () => [] },
})
const emit = defineEmits(['close', 'created'])

const dialogEl = ref(null)
const titleId = 'vh-create-loc-title'
let pointerDownOutside = false

const videos = ref([])
const loadingVideos = ref(false)
const videoQuery = ref('')
const selectedVideoId = ref(null)

const source = ref(null)
const loadingSource = ref(false)
const sourceError = ref('')

// 4 flattened user-friendly modes
// 'volc_interpret' | 'dub' | 'subtitle' | 'openai_interpret'
const modeChoice = ref('volc_interpret')
const targets = ref([])
const targetQuery = ref('')
const removedTargets = ref([])
const visualSpeakerAnalysis = ref(true)
const audio = ref('')
const subtitle = ref('')
const originalLanguage = ref('auto')
const llm = ref('auto')
const asr = ref('auto')
const tts = ref('auto')
const authorized = ref(false)
const submitting = ref(false)
const submitError = ref('')

// Language compliance (off by default)
const complianceOn = ref(false)
const complianceAudience = ref('')
const complianceRegion = ref('')
const AUDIENCES = ['all_ages', 'teen', 'adult']
const REGION_MAX = 80
const complianceUnsupported = computed(() => modeChoice.value === 'openai_interpret')
const complianceActive = computed(() => complianceOn.value && !complianceUnsupported.value)
const complianceInvalid = computed(() =>
  complianceActive.value && !complianceAudience.value && !complianceRegion.value.trim(),
)
const QUICK_LANGS = ['en', 'ja', 'zh', 'ko', 'es', 'fr', 'de']

watch(() => props.open, async (isOpen) => {
  await nextTick()
  const el = dialogEl.value
  if (!el) return
  if (isOpen) {
    submitError.value = ''
    if (!el.open) el.showModal()
    await loadVideos()
    if (props.initialVideoId) {
      selectedVideoId.value = Number(props.initialVideoId)
    } else if (!selectedVideoId.value && videos.value.length) {
      const ready = videos.value.find(v => v.file_exists !== false && !isVideoBusy(v.id)) || videos.value[0]
      selectedVideoId.value = ready.id
    }
  } else if (el.open) {
    el.close()
  }
}, { immediate: true })

watch(() => props.initialVideoId, (vid) => {
  if (props.open && vid) selectedVideoId.value = Number(vid)
})

watch(selectedVideoId, async (vid) => {
  if (!vid || !props.open) return
  await loadSource(vid)
})

async function loadVideos() {
  loadingVideos.value = true
  try {
    const res = await api.videos({ page: 1, page_size: 120 })
    const items = res.items || []
    if (props.initialVideoId && !items.some(v => v.id === Number(props.initialVideoId))) {
      try {
        const extra = await api.video(props.initialVideoId)
        if (extra) items.unshift(extra)
      } catch { /* ignore */ }
    }
    videos.value = items
  } catch (e) {
    submitError.value = e.message
  } finally {
    loadingVideos.value = false
  }
}

async function loadSource(videoId) {
  loadingSource.value = true
  sourceError.value = ''
  source.value = null
  try {
    const data = await api.localizationSource(videoId)
    source.value = data
    const defaults = data.defaults || {}
    llm.value = defaults.llm_provider || 'openai'
    asr.value = defaults.asr_provider || 'openai'
    tts.value = defaults.tts_provider || 'openai'
    visualSpeakerAnalysis.value = data.visual_speaker_analysis ?? true

    // Smart default mode: prefer Volcengine multimodal dubbing when Volcengine is configured
    if (data.configured?.volc && (defaults.interpret === 'volc' || !data.configured?.openai)) {
      modeChoice.value = 'volc_interpret'
    } else if (data.configured?.openai && defaults.interpret === 'openai') {
      modeChoice.value = 'openai_interpret'
    } else {
      modeChoice.value = 'dub'
    }

    const defaultAudio = data.audio_tracks?.find(track => track.default) || data.audio_tracks?.[0]
    audio.value = defaultAudio ? String(defaultAudio.index) : ''
    originalLanguage.value = 'auto'
    subtitle.value = ''
    authorized.value = false

    // Pre-select a sensible default target set if empty (keep user's selection when switching videos if valid)
    const allowed = new Set(languageOptions.value)
    targets.value = targets.value.filter(code => allowed.has(code))
    if (!targets.value.length) {
      if (allowed.has('en')) targets.value.push('en')
      if (allowed.has('ja')) targets.value.push('ja')
    }
  } catch (e) {
    sourceError.value = e.message
  } finally {
    loadingSource.value = false
  }
}

function isVideoBusy(videoId) {
  return props.activeBatches.some(
    b => b.video_id === Number(videoId) && (b.status === 'pending' || b.status === 'running'),
  )
}

const filteredVideos = computed(() => {
  const q = videoQuery.value.trim().toLowerCase()
  if (!q) return videos.value
  return videos.value.filter(v =>
    (v.title || '').toLowerCase().includes(q)
    || (v.uploader || '').toLowerCase().includes(q)
    || String(v.id) === q,
  )
})

const selectedVideo = computed(() => videos.value.find(v => v.id === selectedVideoId.value) || null)
const selectedVideoBusy = computed(() => selectedVideo.value ? isVideoBusy(selectedVideo.value.id) : false)

const resolvedMode = computed(() => {
  if (modeChoice.value === 'volc_interpret' || modeChoice.value === 'openai_interpret') return 'interpret'
  return modeChoice.value
})
const resolvedInterpretProvider = computed(() =>
  modeChoice.value === 'volc_interpret' ? 'volc'
    : modeChoice.value === 'openai_interpret' ? 'openai'
      : undefined,
)

const languageOptions = computed(() => {
  if (!source.value) return []
  const { languages, capabilities } = source.value
  if (resolvedMode.value === 'interpret') {
    const input = originalLanguage.value.split('-')[0]
    const supported = modeChoice.value === 'volc_interpret'
      ? capabilities.volc_interpret
      : capabilities.openai_interpret
    return (supported || []).filter(lang => lang.split('-')[0] !== input)
  }
  if (resolvedMode.value === 'dub' && tts.value === 'volc') return capabilities.volc_tts || []
  return languages || []
})

watch(languageOptions, (allowed) => {
  const removed = targets.value.filter(code => !allowed.includes(code))
  if (removed.length) {
    removedTargets.value = removed
    targets.value = targets.value.filter(code => allowed.includes(code))
  }
})

const quickLanguageOptions = computed(() => {
  const allowed = new Set(languageOptions.value)
  return QUICK_LANGS.filter(code => allowed.has(code)).map(value => ({ value, label: languageLabel(value) }))
})

const filteredTargetOptions = computed(() => {
  const q = targetQuery.value.trim().toLowerCase()
  const opts = languageOptions.value.map(value => ({ value, label: languageLabel(value) }))
  if (!q) return opts
  return opts.filter(o => o.value.toLowerCase().includes(q) || o.label.toLowerCase().includes(q))
})

const subtitleSources = computed(() => {
  if (!selectedVideo.value && !source.value) return []
  const files = (selectedVideo.value?.subtitles || []).map(sub => ({
    key: `sub:${sub.id}`,
    label: `${languageLabel(sub.lang)}${sub.auto_generated ? t('videoDetail.autoTag') : ''}`,
  }))
  const embedded = (source.value?.subtitle_streams || []).map(stream => ({
    key: `stream:${stream.index}`,
    label: `${t('localization.embedded')} · ${languageLabel(stream.lang)}`,
  }))
  return [...files, ...embedded]
})

const needsProviderConfig = computed(() => {
  if (!source.value) return false
  if (modeChoice.value === 'volc_interpret') return !source.value.configured?.volc
  if (modeChoice.value === 'openai_interpret') return !source.value.configured?.openai
  return false
})

const needsCloneAuth = computed(() =>
  resolvedMode.value === 'dub' && tts.value === 'openai' && source.value?.configured?.openai_custom_voice,
)

const modeCards = computed(() => [
  {
    key: 'volc_interpret',
    badge: zh.value ? '多角色 · 视觉+音频' : 'Multi-speaker · Multimodal',
    name: t('localization.createDialog.modeCards.volc_interpret.name'),
    desc: t('localization.createDialog.modeCards.volc_interpret.desc'),
  },
  {
    key: 'dub',
    badge: zh.value ? '译制配音' : 'Subtitle Dub',
    name: t('localization.createDialog.modeCards.dub.name'),
    desc: t('localization.createDialog.modeCards.dub.desc'),
  },
  {
    key: 'subtitle',
    badge: 'SRT / VTT',
    name: t('localization.createDialog.modeCards.subtitle.name'),
    desc: t('localization.createDialog.modeCards.subtitle.desc'),
  },
  {
    key: 'openai_interpret',
    badge: 'OpenAI',
    name: t('localization.createDialog.modeCards.openai_interpret.name'),
    desc: t('localization.createDialog.modeCards.openai_interpret.desc'),
  },
])

function toggleTarget(code) {
  removedTargets.value = []
  if (targets.value.includes(code)) {
    targets.value = targets.value.filter(item => item !== code)
  } else {
    targets.value = [...targets.value, code]
  }
}

function isOutsideDialogBounds(e) {
  const el = dialogEl.value
  if (!el) return false
  const rect = el.getBoundingClientRect()
  return e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom
}

function onBackdropPointerDown(e) {
  pointerDownOutside = e.target === dialogEl.value && isOutsideDialogBounds(e)
}

function onBackdropPointerUp(e) {
  if (pointerDownOutside && e.target === dialogEl.value && isOutsideDialogBounds(e)) {
    requestClose()
  }
  pointerDownOutside = false
}

function requestClose() {
  if (submitting.value) return
  if (dialogEl.value?.open) dialogEl.value.close()
  else emit('close')
}

function handleDialogClose() {
  if (dialogEl.value) dialogEl.value.returnValue = ''
  if (props.open) emit('close')
}

async function submit() {
  if (!selectedVideoId.value || !targets.value.length || submitting.value || selectedVideoBusy.value || needsProviderConfig.value) return
  if (needsCloneAuth.value && !authorized.value) return
  if (complianceInvalid.value) return
  submitting.value = true
  submitError.value = ''
  try {
    const payload = {
      video_id: selectedVideoId.value,
      mode: resolvedMode.value,
      target_languages: targets.value,
      source_language: originalLanguage.value,
    }
    if (audio.value !== '') payload.audio_stream = Number(audio.value)
    if (subtitle.value.startsWith('sub:')) payload.subtitle_id = Number(subtitle.value.slice(4))
    else if (subtitle.value.startsWith('stream:')) payload.subtitle_stream = Number(subtitle.value.slice(7))

    if (resolvedMode.value === 'interpret') {
      payload.interpret_provider = resolvedInterpretProvider.value
      if (modeChoice.value === 'volc_interpret') {
        payload.visual_speaker_analysis = visualSpeakerAnalysis.value
      }
    } else {
      payload.llm_provider = llm.value
      payload.asr_provider = asr.value
      if (resolvedMode.value === 'dub') {
        payload.tts_provider = tts.value
        if (needsCloneAuth.value) payload.clone_authorized = authorized.value
      }
    }
    if (complianceActive.value) {
      const lc = {}
      if (complianceAudience.value) lc.audience = complianceAudience.value
      const region = complianceRegion.value.trim().slice(0, REGION_MAX)
      if (region) lc.region = region
      payload.language_compliance = lc
    }
    const res = await api.createGlobalLocalization(payload)
    submitting.value = false
    emit('created', res.batch)
    if (dialogEl.value?.open) dialogEl.value.close()
    else emit('close')
  } catch (e) {
    submitError.value = e.message
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <dialog
    ref="dialogEl"
    class="vh-dialog w-full"
    closedby="any"
    :aria-labelledby="titleId"
    @close="handleDialogClose"
    @cancel.prevent="requestClose"
    @pointerdown="onBackdropPointerDown"
    @pointerup="onBackdropPointerUp"
  >
    <form
      @submit.prevent="submit"
      class="flex max-h-[88dvh] flex-col overflow-hidden rounded-2xl border border-zinc-700 bg-zinc-900 text-zinc-100 shadow-2xl"
    >
      <!-- Sticky Header -->
      <header class="flex items-start justify-between gap-4 border-b border-zinc-800 px-6 py-4">
        <div class="min-w-0">
          <h2 :id="titleId" class="text-base font-semibold text-zinc-100">
            {{ t('localization.createDialog.title') }}
          </h2>
          <p class="mt-0.5 text-xs text-zinc-400">
            {{ t('localization.createDialog.subtitle') }}
          </p>
        </div>
        <button
          type="button"
          @click="requestClose"
          :aria-label="t('localization.closeForm')"
          class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400"
        >
          ✕
        </button>
      </header>

      <!-- Scrollable Body -->
      <div class="flex-1 space-y-5 overflow-y-auto px-6 py-5">
        <p v-if="submitError" role="alert" class="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
          {{ submitError }}
        </p>

        <!-- 1. Video Picker -->
        <section class="space-y-2">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <label class="text-xs font-medium text-zinc-300">
              1. {{ t('localization.createDialog.videoLabel') }}
            </label>
            <input
              v-model="videoQuery"
              type="search"
              :placeholder="t('localization.createDialog.videoSearch')"
              class="min-h-8 w-56 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-xs text-zinc-200 placeholder-zinc-500 focus:border-indigo-500 focus:outline-none"
            />
          </div>
          <div v-if="loadingVideos" class="py-4 text-center text-xs text-zinc-500">
            {{ t('common.loading') }}
          </div>
          <div v-else-if="!filteredVideos.length" class="rounded-xl border border-zinc-800 bg-zinc-950/40 py-4 text-center text-xs text-zinc-500">
            {{ t('localization.createDialog.noVideos') }}
          </div>
          <div v-else class="grid max-h-48 gap-2 overflow-y-auto pr-1 sm:grid-cols-2">
            <button
              v-for="v in filteredVideos"
              :key="v.id"
              type="button"
              :disabled="v.file_exists === false"
              @click="selectedVideoId = v.id"
              class="flex items-center gap-2.5 rounded-xl border p-2 text-left transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400 disabled:opacity-40"
              :class="selectedVideoId === v.id
                ? 'border-indigo-500 bg-indigo-500/10'
                : 'border-zinc-800 bg-zinc-950/50 hover:border-zinc-700'"
            >
              <div class="vh-media-frame relative h-11 w-16 shrink-0 overflow-hidden rounded-lg bg-zinc-950">
                <img
                  v-if="v.has_thumbnail"
                  :src="`/api/videos/${v.id}/thumbnail`"
                  :alt="v.title"
                  loading="lazy"
                  class="h-full w-full object-cover"
                />
                <span v-if="v.duration" class="vh-media-badge absolute bottom-0.5 right-0.5 rounded bg-black/75 px-1 text-[9px] font-mono text-zinc-100">
                  {{ fmtDuration(v.duration) }}
                </span>
              </div>
              <div class="min-w-0 flex-1">
                <div class="truncate text-xs font-medium text-zinc-200">
                  #{{ v.id }} · {{ v.title }}
                </div>
                <div class="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px] text-zinc-500">
                  <span>{{ platformLabel(v.platform) }}</span>
                  <span v-if="v.uploader" class="truncate">· {{ v.uploader }}</span>
                  <span v-if="isVideoBusy(v.id)" class="text-amber-400">· {{ t('localization.stages.running') }}</span>
                </div>
              </div>
            </button>
          </div>
          <p v-if="selectedVideoBusy" class="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-300">
            {{ t('localization.createDialog.videoBusy') }}
          </p>
        </section>

        <div v-if="loadingSource" class="py-3 text-xs text-zinc-400">
          {{ t('localization.loadingSource') }}
        </div>
        <p v-else-if="sourceError" class="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
          {{ sourceError }}
        </p>

        <template v-else-if="source">
          <!-- 2. Flattened Output Mode Selection -->
          <section class="space-y-2">
            <div class="text-xs font-medium text-zinc-300">
              2. {{ t('localization.createDialog.modeLabel') }}
            </div>
            <div class="grid gap-2.5 sm:grid-cols-2">
              <button
                v-for="card in modeCards"
                :key="card.key"
                type="button"
                @click="modeChoice = card.key"
                class="flex flex-col gap-1 rounded-xl border p-3 text-left transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400"
                :class="modeChoice === card.key
                  ? 'border-indigo-500 bg-indigo-500/10'
                  : 'border-zinc-800 bg-zinc-950/40 hover:border-zinc-700'"
              >
                <div class="flex items-center justify-between gap-2">
                  <span class="text-xs font-medium text-zinc-100">{{ card.name }}</span>
                  <span class="shrink-0 rounded-full bg-zinc-800 px-2 py-0.5 text-[10px] text-indigo-300">
                    {{ card.badge }}
                  </span>
                </div>
                <p class="text-[11px] leading-relaxed text-zinc-400">{{ card.desc }}</p>
              </button>
            </div>

            <!-- Visual Speaker Profiling Toggle -->
            <label
              v-if="modeChoice === 'volc_interpret'"
              class="flex cursor-pointer items-start gap-2.5 rounded-xl border border-indigo-500/30 bg-indigo-500/5 px-3.5 py-2.5 text-xs"
            >
              <input v-model="visualSpeakerAnalysis" type="checkbox" class="mt-0.5 accent-indigo-500" />
              <div>
                <div class="font-medium text-indigo-300">
                  {{ t('localization.createDialog.visualToggle') }}
                </div>
                <div class="mt-0.5 text-[11px] text-zinc-400">
                  {{ t('localization.createDialog.visualToggleHint') }}
                </div>
              </div>
            </label>

            <p v-if="needsProviderConfig" class="text-xs text-amber-300">
              {{ modeChoice === 'volc_interpret' ? t('localization.volcRequired') : t('localization.openaiRequired') }}
              <router-link to="/settings" @click="requestClose" class="ml-1 underline hover:text-indigo-300">
                {{ t('localization.providerSettings') }} →
              </router-link>
            </p>
          </section>

          <!-- 3. Target Languages -->
          <section class="space-y-2.5">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="text-xs font-medium text-zinc-300">
                3. {{ t('localization.targets') }}
                <span class="text-zinc-500">({{ targets.length }})</span>
              </span>
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="text-[11px] text-zinc-500">{{ t('localization.createDialog.quickLangs') }}:</span>
                <button
                  v-for="item in quickLanguageOptions"
                  :key="`quick-${item.value}`"
                  type="button"
                  :aria-pressed="targets.includes(item.value)"
                  @click="toggleTarget(item.value)"
                  class="rounded-full border px-2.5 py-0.5 text-xs transition-colors"
                  :class="targets.includes(item.value)
                    ? 'border-indigo-500 bg-indigo-500/20 text-indigo-300 font-medium'
                    : 'border-zinc-700 bg-zinc-950 text-zinc-400 hover:border-zinc-500 hover:text-zinc-200'"
                >
                  {{ targets.includes(item.value) ? '✓ ' : '+ ' }}{{ item.label }}
                </button>
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-2">
              <input
                v-model="targetQuery"
                type="search"
                :placeholder="t('localization.findLanguage')"
                class="min-h-8 w-52 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-xs text-zinc-200 placeholder-zinc-500 focus:border-indigo-500 focus:outline-none"
              />
              <span v-if="!targets.length" class="text-xs text-amber-400">
                {{ t('localization.pickTarget') }}
              </span>
            </div>

            <div class="flex max-h-32 flex-wrap gap-1.5 overflow-y-auto rounded-xl border border-zinc-800 bg-zinc-950/40 p-2.5">
              <button
                v-for="opt in filteredTargetOptions"
                :key="opt.value"
                type="button"
                :aria-pressed="targets.includes(opt.value)"
                @click="toggleTarget(opt.value)"
                class="rounded-lg border px-2 py-1 text-xs transition-colors"
                :class="targets.includes(opt.value)
                  ? 'border-indigo-500 bg-indigo-500/20 text-indigo-300'
                  : 'border-zinc-800 bg-zinc-900/60 text-zinc-400 hover:border-zinc-700 hover:text-zinc-200'"
              >
                {{ opt.label }} <span class="font-mono text-[10px] opacity-65">{{ opt.value }}</span>
              </button>
              <span v-if="!filteredTargetOptions.length" class="text-xs text-zinc-500">
                {{ t('localization.noMatchingLanguages') }}
              </span>
            </div>
            <p v-if="removedTargets.length" class="text-[11px] text-amber-300">
              {{ t('localization.languagesRemoved', { languages: removedTargets.map(languageLabel).join('、') }) }}
            </p>
          </section>

          <!-- Language compliance -->
          <section class="space-y-2 rounded-xl border border-zinc-800 bg-zinc-950/40 p-3">
            <label class="flex items-start gap-2.5 text-xs" :class="complianceUnsupported ? 'cursor-not-allowed opacity-60' : 'cursor-pointer'">
              <input
                v-model="complianceOn"
                type="checkbox"
                :disabled="complianceUnsupported"
                class="mt-0.5 accent-indigo-500"
              />
              <div>
                <div class="font-medium text-zinc-200">{{ t('localization.compliance.toggle') }}</div>
                <div class="mt-0.5 text-[11px] text-zinc-400">{{ t('localization.compliance.toggleHint') }}</div>
              </div>
            </label>
            <p v-if="complianceUnsupported" class="text-[11px] text-amber-300">
              {{ t('localization.compliance.unsupportedInterpret') }}
            </p>
            <div v-else-if="complianceOn" class="grid gap-3 sm:grid-cols-2">
              <label class="space-y-1 text-xs">
                <span class="text-zinc-400">{{ t('localization.compliance.audience') }}</span>
                <select v-model="complianceAudience" class="min-h-8 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2 text-xs text-zinc-200">
                  <option value="">{{ t('localization.compliance.audienceNone') }}</option>
                  <option v-for="a in AUDIENCES" :key="a" :value="a">{{ t(`localization.compliance.audienceMap.${a}`) }}</option>
                </select>
              </label>
              <label class="space-y-1 text-xs">
                <span class="text-zinc-400">{{ t('localization.compliance.region') }}</span>
                <input
                  v-model="complianceRegion"
                  type="text"
                  :maxlength="REGION_MAX"
                  :placeholder="t('localization.compliance.regionPlaceholder')"
                  class="min-h-8 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-xs text-zinc-200 placeholder-zinc-500 focus:border-indigo-500 focus:outline-none"
                />
              </label>
              <p v-if="complianceInvalid" class="text-[11px] text-amber-400 sm:col-span-2">
                {{ t('localization.compliance.needOne') }}
              </p>
            </div>
            <p v-if="complianceActive" class="text-[11px] leading-relaxed text-zinc-500">
              {{ t('localization.compliance.disclaimer') }}
            </p>
          </section>

          <!-- Collapsible Advanced Settings -->
          <details class="rounded-xl border border-zinc-800 bg-zinc-950/40 p-3">
            <summary class="cursor-pointer select-none text-xs font-medium text-zinc-300">
              {{ t('localization.advancedSettings') }}
            </summary>
            <div class="mt-3 grid gap-3 sm:grid-cols-3">
              <label class="space-y-1 text-xs">
                <span class="text-zinc-400">{{ t('localization.audioSource') }}</span>
                <select v-model="audio" class="min-h-8 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2 text-xs text-zinc-200">
                  <option v-for="track in source.audio_tracks" :key="track.index" :value="String(track.index)">
                    #{{ track.index }} · {{ languageLabel(track.lang) }}
                  </option>
                </select>
              </label>
              <label class="space-y-1 text-xs">
                <span class="text-zinc-400">{{ t('localization.originalLanguage') }}</span>
                <select v-model="originalLanguage" class="min-h-8 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2 text-xs text-zinc-200">
                  <option value="auto">{{ t('localization.automatic') }}</option>
                  <option v-for="lang in source.languages" :key="`src-${lang}`" :value="lang">{{ languageLabel(lang) }}</option>
                </select>
              </label>
              <label class="space-y-1 text-xs">
                <span class="text-zinc-400">{{ t('localization.subtitleSource') }}</span>
                <select v-model="subtitle" class="min-h-8 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2 text-xs text-zinc-200">
                  <option value="">{{ t('localization.automatic') }}</option>
                  <option v-for="sub in subtitleSources" :key="sub.key" :value="sub.key">{{ sub.label }}</option>
                </select>
              </label>
            </div>
            <div v-if="resolvedMode !== 'interpret'" class="mt-3 grid gap-3 sm:grid-cols-3">
              <label class="space-y-1 text-xs">
                <span class="text-zinc-400">{{ t('localization.llm') }}</span>
                <select v-model="llm" class="min-h-8 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2 text-xs text-zinc-200">
                  <option value="openai">OpenAI</option>
                  <option value="volc">{{ t('localization.providers.volc') }}</option>
                </select>
              </label>
              <label class="space-y-1 text-xs">
                <span class="text-zinc-400">{{ t('localization.asr') }}</span>
                <select v-model="asr" class="min-h-8 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2 text-xs text-zinc-200">
                  <option value="openai">OpenAI</option>
                  <option value="volc">{{ t('localization.providers.volc') }}</option>
                </select>
              </label>
              <label v-if="resolvedMode === 'dub'" class="space-y-1 text-xs">
                <span class="text-zinc-400">{{ t('localization.tts') }}</span>
                <select v-model="tts" class="min-h-8 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2 text-xs text-zinc-200">
                  <option value="openai">OpenAI</option>
                  <option value="volc">{{ t('localization.providers.volc') }}</option>
                </select>
              </label>
            </div>
            <label v-if="needsCloneAuth" class="mt-3 flex items-center gap-2 text-xs text-zinc-300">
              <input v-model="authorized" type="checkbox" class="accent-indigo-500" />
              <span>{{ t('localization.authorization') }}</span>
            </label>
          </details>
        </template>
      </div>

      <!-- Sticky Footer -->
      <footer class="flex flex-wrap items-center justify-between gap-3 border-t border-zinc-800 bg-zinc-900/95 px-6 py-3.5">
        <span class="text-xs text-zinc-400">
          {{ targets.length ? t('localization.createDialog.summaryCta', { count: targets.length }) : t('localization.pickTarget') }}
        </span>
        <div class="flex items-center gap-2">
          <button
            type="button"
            @click="requestClose"
            class="min-h-9 rounded-lg border border-zinc-700 px-3.5 text-xs text-zinc-300 hover:border-zinc-500"
          >
            {{ t('localization.cancel') }}
          </button>
          <button
            type="submit"
            :disabled="submitting || loadingSource || !selectedVideoId || !targets.length || selectedVideoBusy || needsProviderConfig || (needsCloneAuth && !authorized) || complianceInvalid"
            class="min-h-9 rounded-lg bg-indigo-500 px-4 text-xs font-medium text-white hover:bg-indigo-400 disabled:opacity-40"
          >
            {{ submitting ? t('localization.stages.running') : t('localization.start') }}
          </button>
        </div>
      </footer>
    </form>
  </dialog>
</template>
