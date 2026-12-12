<script setup>
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { api } from '../api.js'
import { localDateTime, scheduledTime, timeZone, visibilityFor } from '../forms.js'
import { useVideoPicker } from '../useVideoPicker.js'
import VideoPages from './VideoPages.vue'
import { fmtDuration, languageLabel, platformLabel } from '../format.js'
import { isZh, t } from '../i18n.js'
import PlatformTag from './PlatformTag.vue'

const props = defineProps({
  open: Boolean,
  initialVideoId: { type: [Number, String, null], default: null },
  initialLocalizationId: { type: [Number, String, null], default: null },
})
const emit = defineEmits(['close', 'created'])

const dialogEl = ref(null)
const titleId = 'vh-create-upload-title'
let pointerDownOutside = false

const platformsMeta = ref([])
const readinessMap = ref({})
const { videos, videoQuery, selectedVideoId, selectedVideo, page, hasMore, loadingVideos, videoError, search } =
  useVideoPicker(props, loadSources)
const checking = ref('')
let openSequence = 0

const sources = ref(null)
const loadingSources = ref(false)
const sourceError = ref('')

// Source selections
const selectedLocId = ref('') // '' = original video, or String(loc.id)
const selectedSubKey = ref('auto') // 'auto' | 'none' | 'sub:<id>'
const language = ref('zh')

// Mode: 'preview' (single platform) | 'auto' (multi-platform)
const workflowMode = ref('preview')
const selectedPlatform = ref('bilibili')
const selectedPlatforms = ref(['bilibili'])
const perPlatformConfig = reactive({})

// Single-platform options & editable metadata
const singleSubtitleMode = ref('')
const singleVisibility = ref('')
const singleScheduledAt = ref('')
const llmProvider = ref('')
const customPrompt = ref('')
const generating = ref(false)
const generateError = ref('')
const metaForm = reactive({
  title: '',
  category_id: '',
  category_name: '',
  tagsText: '',
  description: '',
  copyright: 2,
  source_url: '',
  summary_notes: '',
  llm_provider: '',
  llm_model: '',
})

const submitting = ref(false)
const submitError = ref('')

const COMMON_LANGUAGES = ['zh', 'zh-hant', 'en', 'ja', 'ko', 'es', 'fr', 'de', 'pt', 'ru']

watch(() => props.open, async isOpen => {
  const seq = ++openSequence
  await nextTick()
  const el = dialogEl.value
  if (!el || seq !== openSequence) return
  if (!isOpen) {
    if (el.open) el.close()
    sources.value = null
    return
  }
  submitError.value = generateError.value = checking.value = ''
  singleScheduledAt.value = singleVisibility.value = singleSubtitleMode.value = ''
  selectedPlatforms.value = ['bilibili']
  selectedPlatform.value = 'bilibili'
  workflowMode.value = 'preview'
  llmProvider.value = customPrompt.value = ''
  for (const key of Object.keys(perPlatformConfig)) delete perPlatformConfig[key]
  platformsMeta.value = []
  readinessMap.value = {}
  if (!el.open) el.showModal()
  await loadPlatforms(seq)
}, { immediate: true })

async function loadPlatforms(seq) {
  try {
    const res = await api.uploadPlatforms()
    if (seq !== openSequence) return
    platformsMeta.value = res.platforms || []
    metaForm.copyright = platformsMeta.value.find(p => p.supports_copyright)?.default_copyright ?? 2
    readinessMap.value = res.readiness || {}
    for (const cap of platformsMeta.value) {
      if (!perPlatformConfig[cap.platform]) {
        perPlatformConfig[cap.platform] = {
          subtitle_mode: cap.default_subtitle_mode,
          visibility: cap.default_visibility,
          scheduled_at: '',
        }
      }
    }
    syncSinglePlatformDefaults()
  } catch (e) {
    if (seq === openSequence) submitError.value = e.message
  }
}

async function checkAccount(pid) {
  const seq = openSequence
  checking.value = pid
  try {
    const res = await api.checkUploadPlatform(pid)
    if (seq === openSequence) readinessMap.value[pid] = res.readiness
  } catch (e) {
    if (seq === openSequence) readinessMap.value[pid] = { ...readinessMap.value[pid], ready: false, live_message: e.message }
  } finally {
    if (seq === openSequence) checking.value = ''
  }
}

async function loadSources(videoId, current) {
  loadingSources.value = true
  sourceError.value = ''
  sources.value = null
  try {
    const data = await api.uploadSources(videoId)
    if (!current()) return
    if (data.video?.id !== videoId || data.video.created_at !== selectedVideo.value?.created_at) {
      throw new Error(t('uploads.dialog.videoChanged'))
    }
    const requested = Number(props.initialVideoId) === videoId && props.initialLocalizationId != null
    const picked = requested ? data.localizations.find(l => l.id === Number(props.initialLocalizationId)) : null
    if (requested && (!picked || (picked.mode !== 'subtitle' && !picked.has_dub)
      || (picked.mode === 'subtitle' && !picked.has_subtitle))) {
      throw new Error(t('uploads.dialog.unavailableSource'))
    }
    sources.value = data
    if (picked) {
      selectedLocId.value = String(picked.id)
      language.value = picked.language || 'zh'
      selectedSubKey.value = picked.has_subtitle ? 'auto' : 'none'
    } else {
      selectedLocId.value = ''
      const firstSub = data.subtitles?.[0]
      language.value = firstSub?.lang || 'zh'
      selectedSubKey.value = firstSub ? `sub:${firstSub.id}` : 'none'
    }
    // Prefill title/desc cleanly from source video
    metaForm.title = (data.video?.title || '').slice(0, activeCap.value?.title_max_len || 80)
    metaForm.description = ''
    metaForm.tagsText = (data.video?.tags || []).slice(0, activeCap.value?.max_tags || 10).join(', ')
    metaForm.source_url = data.video?.url || ''
    metaForm.summary_notes = ''
    metaForm.llm_model = metaForm.llm_provider = ''
    metaForm.copyright = platformsMeta.value.find(p => p.supports_copyright)?.default_copyright ?? 2
    syncSinglePlatformDefaults()
  } catch (e) {
    if (current()) sourceError.value = e.message
  } finally {
    if (current()) loadingSources.value = false
  }
}

const selectedLoc = computed(() =>
  (sources.value?.localizations || []).find(l => String(l.id) === selectedLocId.value) || null,
)

const resolvedVideoSource = computed(() =>
  selectedLoc.value?.has_dub ? 'localized_dub' : 'original',
)

const resolvedSubtitleSource = computed(() => {
  if (selectedSubKey.value === 'none') return 'none'
  if (selectedSubKey.value.startsWith('sub:')) return 'library'
  if (selectedLoc.value?.has_subtitle) return 'localized'
  return sources.value?.subtitles?.length ? 'library' : 'none'
})

const resolvedSubtitleId = computed(() => {
  if (selectedSubKey.value.startsWith('sub:')) {
    return Number(selectedSubKey.value.slice(4))
  }
  if (resolvedSubtitleSource.value === 'library' && sources.value?.subtitles?.length) {
    return sources.value.subtitles[0].id
  }
  return null
})

const hasAvailableSubtitle = computed(() => resolvedSubtitleSource.value !== 'none')

watch(selectedLocId, () => {
  if (selectedLoc.value) {
    language.value = selectedLoc.value.language || 'zh'
    if (selectedLoc.value.has_subtitle) selectedSubKey.value = 'auto'
  }
  if (!selectedLoc.value?.has_subtitle && selectedSubKey.value === 'auto') selectedSubKey.value = 'none'
  syncSinglePlatformDefaults()
})

const activeCap = computed(() =>
  platformsMeta.value.find(p => p.platform === selectedPlatform.value) || null,
)

function syncSinglePlatformDefaults() {
  const cap = activeCap.value
  if (!cap) return
  if (!cap.subtitle_modes.includes(singleSubtitleMode.value)) singleSubtitleMode.value = cap.default_subtitle_mode
  singleVisibility.value = visibilityFor(cap, singleVisibility.value)
  if (cap.categories?.length && !cap.categories.some(c => c.id === metaForm.category_id)) {
    metaForm.category_id = cap.categories[0].id
    metaForm.category_name = cap.categories[0].name
  }
  if (metaForm.title && metaForm.title.length > cap.title_max_len) {
    metaForm.title = metaForm.title.slice(0, cap.title_max_len)
  }
}

watch(selectedPlatform, () => {
  singleScheduledAt.value = ''
  syncSinglePlatformDefaults()
})
watch(singleVisibility, vis => {
  if (vis !== 'scheduled') singleScheduledAt.value = ''
})

function catLabel(cat) {
  const name = isZh.value ? (cat.name_zh || cat.name) : (cat.name_en || cat.name)
  return cat.parent ? `${cat.parent} / ${name}` : name
}

function toggleBatchPlatform(pid) {
  const idx = selectedPlatforms.value.indexOf(pid)
  if (idx >= 0) {
    selectedPlatforms.value.splice(idx, 1)
    perPlatformConfig[pid].scheduled_at = ''
  }
  else selectedPlatforms.value.push(pid)
}

function generationInput() {
  return JSON.stringify([openSequence, selectedVideoId.value, selectedPlatform.value, selectedLocId.value,
    selectedSubKey.value, language.value, metaForm, llmProvider.value, customPrompt.value, workflowMode.value])
}
async function generateWithLlm() {
  if (!selectedVideoId.value || generating.value) return
  const input = generationInput()
  generating.value = true
  generateError.value = ''
  try {
    const res = await api.generateUploadMetadata({
      video_id: selectedVideoId.value,
      platform: selectedPlatform.value,
      language: language.value || 'zh',
      localization_task_id: selectedLoc.value?.id ?? null,
      subtitle_id: resolvedSubtitleId.value,
      subtitle_source: resolvedSubtitleSource.value,
      llm_provider: llmProvider.value || null,
      custom_prompt: customPrompt.value.trim(),
      copyright: activeCap.value?.supports_copyright ? Number(metaForm.copyright) : null,
    })
    if (input !== generationInput()) return
    const m = res.metadata || {}
    metaForm.title = m.title || ''
    metaForm.description = m.description || ''
    metaForm.category_id = m.category_id || ''
    metaForm.category_name = m.category_name || ''
    metaForm.tagsText = (m.tags || []).join(', ')
    metaForm.summary_notes = m.summary_notes || ''
    metaForm.llm_provider = m.llm_provider || ''
    metaForm.llm_model = m.llm_model || ''
    if (m.copyright) metaForm.copyright = m.copyright
    if (m.source_url !== undefined) metaForm.source_url = m.source_url
  } catch (e) {
    if (input === generationInput()) generateError.value = e.message
  } finally {
    generating.value = false
  }
}

const targets = computed(() => {
  const single = workflowMode.value === 'preview'
  return (single ? [selectedPlatform.value] : selectedPlatforms.value).map(pid => {
    const config = single
      ? { visibility: singleVisibility.value, scheduled_at: singleScheduledAt.value, subtitle_mode: singleSubtitleMode.value }
      : perPlatformConfig[pid] || {}
    return {
      pid, visibility: config.visibility,
      when: scheduledTime(config.visibility, config.scheduled_at),
      subtitle: hasAvailableSubtitle.value ? config.subtitle_mode : 'none',
      account: readinessMap.value[pid],
      cap: platformsMeta.value.find(p => p.platform === pid),
    }
  })
})

const canSubmit = computed(() => {
  if (loadingSources.value || generating.value || submitting.value || checking.value || !selectedVideoId.value
    || sources.value?.video?.id !== selectedVideoId.value || !sources.value?.video?.file_exists) return false
  if (workflowMode.value === 'preview' ? !metaForm.title.trim() : !sources.value?.llm?.configured) return false
  return targets.value.length > 0 && targets.value.every(row => row.account?.ready
    && row.cap?.visibilities.includes(row.visibility) && row.cap.subtitle_modes.includes(row.subtitle)
    && (row.visibility !== 'scheduled' || row.when))
})

async function submit() {
  if (!canSubmit.value) return
  if (targets.value.some(item => item.when && Date.parse(item.when) <= Date.now())) {
    submitError.value = t('uploads.dialog.futureTime')
    return
  }
  const publicTargets = targets.value.filter(item => ['scheduled', 'public'].includes(item.visibility))
  if (publicTargets.length) {
    const lines = publicTargets.map(({ pid, visibility, account, when }) => [
      platformLabel(pid), account.nickname || t('uploads.dialog.accountUnknown'), t('uploads.account.' + (account.account_source || 'none')),
      t('uploads.visibilities.' + visibility), when && localDateTime(when).replace('T', ' ') + ' (' + timeZone + ')',
    ].filter(Boolean).join(' · '))
    if (!window.confirm(t('uploads.dialog.confirmPublic', {
      title: '#' + selectedVideoId.value + ' · ' + selectedVideo.value.title, platforms: lines.join('\n'),
    }))) return
  }
  submitting.value = true
  submitError.value = ''
  try {
    let payload
    if (workflowMode.value === 'preview') {
      const tags = metaForm.tagsText.split(/[,，]/).map(s => s.trim()).filter(Boolean)
      payload = {
        video_id: selectedVideoId.value,
        platform: selectedPlatform.value,
        account_revision: targets.value[0].account.account_revision,
        localization_task_id: selectedLoc.value?.id ?? null,
        subtitle_id: resolvedSubtitleId.value,
        language: language.value || 'zh',
        video_source: resolvedVideoSource.value,
        subtitle_mode: hasAvailableSubtitle.value ? singleSubtitleMode.value : 'none',
        subtitle_source: resolvedSubtitleSource.value,
        visibility: singleVisibility.value,
        scheduled_at: targets.value[0].when,
        auto_generate_metadata: false,
        llm_provider: llmProvider.value || null,
        custom_prompt: customPrompt.value.trim(),
        metadata: {
          title: metaForm.title.trim(),
          description: metaForm.description.trim(),
          category_id: metaForm.category_id,
          category_name: metaForm.category_name,
          tags,
          summary_notes: metaForm.summary_notes,
          llm_provider: metaForm.llm_provider,
          llm_model: metaForm.llm_model,
          ...(activeCap.value?.supports_copyright ? {
            copyright: Number(metaForm.copyright),
            source_url: metaForm.source_url.trim(),
          } : {}),
        },
      }
    } else {
      const overrides = {}
      for (const { pid, subtitle, visibility, when, account } of targets.value) {
        overrides[pid] = {
          account_revision: account.account_revision,
          subtitle_mode: subtitle,
          subtitle_source: subtitle === 'none' ? 'none' : resolvedSubtitleSource.value,
          visibility,
          scheduled_at: when,
        }
      }
      payload = {
        video_id: selectedVideoId.value,
        platforms: [...selectedPlatforms.value],
        localization_task_id: selectedLoc.value?.id ?? null,
        subtitle_id: resolvedSubtitleId.value,
        language: language.value || 'zh',
        video_source: resolvedVideoSource.value,
        subtitle_source: resolvedSubtitleSource.value,
        auto_generate_metadata: true,
        llm_provider: llmProvider.value || null,
        custom_prompt: customPrompt.value.trim(),
        platform_overrides: overrides,
      }
    }
    payload.expected_video_created_at = selectedVideo.value.created_at
    const res = await api.createUpload(payload)
    emit('created', res)
  } catch (e) {
    if (e.status === 409) {
      for (const row of targets.value) {
        readinessMap.value[row.pid] = { ready: false, live_message: t('uploads.dialog.checkAgain') }
      }
    }
    submitError.value = e.message
  } finally {
    submitting.value = false
  }
}

function close() {
  if (!submitting.value && props.open) emit('close')
}
function onPointerDown(e) {
  pointerDownOutside = e.target === dialogEl.value
}
function onPointerUp(e) {
  if (pointerDownOutside && e.target === dialogEl.value) close()
  pointerDownOutside = false
}
</script>

<template>
  <dialog
    ref="dialogEl"
    class="vh-dialog vh-dialog-lg"
    closedby="closerequest"
    :aria-labelledby="titleId"
    @close="close"
    @cancel.prevent="close"
    @pointerdown="onPointerDown"
    @pointerup="onPointerUp"
  >
    <div class="flex max-h-[90dvh] flex-col overflow-hidden rounded-2xl border border-zinc-700 bg-zinc-900 text-zinc-100 shadow-2xl">
      <!-- Header -->
      <div class="flex items-center justify-between border-b border-zinc-800 px-5 py-3.5">
        <h2 :id="titleId" class="text-sm font-semibold">{{ t('uploads.dialog.title') }}</h2>
        <button type="button" :aria-label="t('localization.closeForm')" :disabled="submitting" @click="close"
          class="min-h-8 rounded-lg px-2 text-xs text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200">
          ✕
        </button>
      </div>

      <!-- Body -->
      <div class="flex-1 space-y-5 overflow-y-auto p-5 text-xs">
        <!-- Step 1: Source selection -->
        <section class="space-y-3 rounded-xl border border-zinc-800 bg-zinc-950/50 p-4">
          <div class="font-medium text-zinc-200">{{ t('uploads.dialog.stepSource') }}</div>
          <div class="grid gap-3 sm:grid-cols-2">
            <div class="space-y-1.5 sm:col-span-2">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="text-zinc-400">{{ t('uploads.dialog.videoLabel') }}</span>
                <input v-model="videoQuery" type="search" :placeholder="t('uploads.dialog.searchVideo')"
                  class="w-48 rounded-lg border border-zinc-700 bg-zinc-950 px-2 py-1 text-[11px] text-zinc-200 placeholder-zinc-500 focus:border-indigo-500 focus:outline-none" />
              </div>
              <select v-model="selectedVideoId" :aria-label="t('uploads.dialog.videoLabel')"
                class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-2 text-xs text-zinc-200 focus:border-indigo-500 focus:outline-none">
                <option v-if="selectedVideo && !videos.some(v => v.id === selectedVideo.id)" :value="selectedVideo.id">
                  #{{ selectedVideo.id }} · {{ selectedVideo.title }}
                </option>
                <option v-for="v in videos" :key="v.id" :value="v.id">
                  #{{ v.id }} · {{ v.title }} ({{ fmtDuration(v.duration) }})
                </option>
              </select>
              <p v-if="!videos.length && !loadingVideos" class="text-zinc-400">{{ t('localization.createDialog.noVideos') }}</p>
              <VideoPages :page="page" :loading="loadingVideos" :has-more="hasMore" :error="videoError"
                @page="p => search(p, !selectedVideoId && !!initialVideoId)" />
            </div>

            <div v-if="loadingSources" class="sm:col-span-2 text-zinc-500">{{ t('videoDetail.loading') }}</div>
            <div v-else-if="sourceError" class="sm:col-span-2 text-red-400">{{ sourceError }}</div>
            <template v-else-if="sources">
              <label class="space-y-1">
                <span class="text-zinc-400">{{ t('uploads.dialog.audioVideoSource') }}</span>
                <select v-model="selectedLocId"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-2 text-xs text-zinc-200 focus:border-indigo-500 focus:outline-none">
                  <option v-for="loc in sources.localizations" :key="loc.id" :value="String(loc.id)"
                    :disabled="loc.mode === 'subtitle' ? !loc.has_subtitle : !loc.has_dub">
                    {{ languageLabel(loc.language) }} · {{ loc.has_dub ? t('uploads.dialog.dubVersion') : t('uploads.dialog.subOnlyVersion') }} (#{{ loc.id }})
                  </option>
                  <option value="">{{ t('uploads.dialog.originalVideo') }}</option>
                </select>
              </label>

              <label class="space-y-1">
                <span class="text-zinc-400">{{ t('uploads.dialog.targetLangLabel') }}</span>
                <select v-model="language"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-2 text-xs text-zinc-200 focus:border-indigo-500 focus:outline-none">
                  <option v-if="language && !COMMON_LANGUAGES.includes(language)" :value="language">{{ languageLabel(language) }} ({{ language }})</option>
                  <option v-for="code in COMMON_LANGUAGES" :key="code" :value="code">{{ languageLabel(code) }} ({{ code }})</option>
                </select>
              </label>

              <label class="space-y-1 sm:col-span-2">
                <span class="text-zinc-400">{{ t('uploads.dialog.subtitleSourceLabel') }}</span>
                <select v-model="selectedSubKey"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-2 text-xs text-zinc-200 focus:border-indigo-500 focus:outline-none">
                  <option v-if="selectedLoc?.has_subtitle" value="auto">
                    {{ t('uploads.dialog.subtitleLocalizedOption') }} ({{ languageLabel(selectedLoc.language) }})
                  </option>
                  <option v-for="sub in sources.subtitles" :key="sub.id" :value="`sub:${sub.id}`">
                    {{ languageLabel(sub.lang) }}{{ sub.auto_generated ? t('videoDetail.autoTag') : '' }} ({{ sub.format.toUpperCase() }})
                  </option>
                  <option value="none">{{ t('uploads.dialog.subtitleNoneOption') }}</option>
                </select>
              </label>
            </template>
          </div>
        </section>

        <!-- Step 2: Workflow Mode & Target Platforms -->
        <section class="space-y-3 rounded-xl border border-zinc-800 bg-zinc-950/50 p-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-medium text-zinc-200">{{ t('uploads.dialog.stepPlatforms') }}</span>
            <div class="inline-flex gap-1 rounded-lg border border-zinc-800 bg-zinc-900 p-1">
              <button type="button" @click="workflowMode = 'preview'"
                class="rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors"
                :class="workflowMode === 'preview' ? 'bg-indigo-500 text-white' : 'text-zinc-400 hover:text-zinc-200'">
                {{ t('uploads.dialog.modePreview') }}
              </button>
              <button type="button" @click="workflowMode = 'auto'"
                class="rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors"
                :class="workflowMode === 'auto' ? 'bg-indigo-500 text-white' : 'text-zinc-400 hover:text-zinc-200'">
                {{ t('uploads.dialog.modeAuto') }}
              </button>
            </div>
          </div>

          <!-- Single platform picker -->
          <template v-if="workflowMode === 'preview'">
            <div class="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
              <button v-for="cap in platformsMeta" :key="cap.platform" type="button"
                @click="selectedPlatform = cap.platform"
                class="flex flex-col items-start gap-1.5 rounded-xl border p-3 text-left transition-colors"
                :class="selectedPlatform === cap.platform
                  ? 'border-indigo-500 bg-indigo-500/15'
                  : 'border-zinc-800 bg-zinc-900/60 hover:border-zinc-700'">
                <div class="flex w-full items-center justify-between gap-1">
                  <PlatformTag :platform="cap.platform" />
                  <span class="rounded-full px-1.5 py-0.5 text-[10px]"
                    :class="readinessMap[cap.platform]?.ready ? 'bg-emerald-500/15 text-emerald-300' : 'bg-amber-500/15 text-amber-300'">
                    {{ readinessMap[cap.platform]?.ready ? t('uploads.dialog.readyBadge') : t('uploads.dialog.notReadyBadge') }}
                  </span>
                </div>
                <div class="text-[10px] text-zinc-400">{{ t(`uploads.engines.${cap.engine}`) }}</div>
                <div v-if="!readinessMap[cap.platform]?.ready" class="text-[10px] text-amber-300/90">
                  {{ !readinessMap[cap.platform]?.cookies_valid_shape ? t('uploads.dialog.cookiesMissing') : t('uploads.dialog.browserMissing') }}
                </div>
              </button>
            </div>

            <div class="grid gap-3 pt-1 sm:grid-cols-2">
              <label class="space-y-1">
                <span class="text-zinc-400">{{ t('uploads.dialog.subtitleModeLabel') }}</span>
                <select :value="hasAvailableSubtitle ? singleSubtitleMode : 'none'" @change="singleSubtitleMode = $event.target.value"
                  :disabled="!hasAvailableSubtitle"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 disabled:opacity-50">
                  <option v-for="mode in (activeCap?.subtitle_modes || ['none'])" :key="mode" :value="mode">
                    {{ t(`uploads.subtitleModes.${mode}`) }}
                  </option>
                </select>
              </label>

              <label class="space-y-1">
                <span class="text-zinc-400">{{ t('uploads.dialog.visibilityLabel') }}</span>
                <select v-model="singleVisibility"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200">
                  <option v-if="!singleVisibility" disabled value="">{{ t('uploads.unavailableVisibility') }}</option>
                  <option v-for="vis in (activeCap?.visibilities || ['private'])" :key="vis" :value="vis">
                    {{ t(`uploads.visibilities.${vis}`) }}
                  </option>
                </select>
              </label>

              <label v-if="singleVisibility === 'scheduled'" class="space-y-1 sm:col-span-2">
                <span class="text-zinc-400">{{ t('uploads.dialog.scheduledAtLabel') }} ({{ timeZone }})</span>
                <input v-model="singleScheduledAt" type="datetime-local"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200" />
              </label>
            </div>
          </template>

          <!-- Multi-platform auto picker -->
          <template v-else>
            <div class="space-y-2">
              <div v-for="cap in platformsMeta" :key="cap.platform"
                class="flex flex-wrap items-center justify-between gap-2 rounded-xl border p-3"
                :class="selectedPlatforms.includes(cap.platform) ? 'border-indigo-500/60 bg-indigo-500/10' : 'border-zinc-800 bg-zinc-900/50'">
                <label class="flex cursor-pointer items-center gap-2.5">
                  <input type="checkbox" :checked="selectedPlatforms.includes(cap.platform)" @change="toggleBatchPlatform(cap.platform)"
                    class="size-4 accent-indigo-500" />
                  <PlatformTag :platform="cap.platform" />
                  <span class="rounded-full px-1.5 py-0.5 text-[10px]"
                    :class="readinessMap[cap.platform]?.ready ? 'bg-emerald-500/15 text-emerald-300' : 'bg-amber-500/15 text-amber-300'">
                    {{ readinessMap[cap.platform]?.ready ? t('uploads.dialog.readyBadge') : (!readinessMap[cap.platform]?.cookies_valid_shape ? t('uploads.dialog.cookiesMissing') : t('uploads.dialog.browserMissing')) }}
                  </span>
                </label>

                <div v-if="selectedPlatforms.includes(cap.platform)" class="flex flex-wrap items-center gap-2">
                  <select :value="hasAvailableSubtitle ? perPlatformConfig[cap.platform].subtitle_mode : 'none'"
                    @change="perPlatformConfig[cap.platform].subtitle_mode = $event.target.value" :disabled="!hasAvailableSubtitle"
                    :aria-label="platformLabel(cap.platform) + ' ' + t('uploads.dialog.subtitleModeLabel')"
                    class="rounded-lg border border-zinc-700 bg-zinc-950 px-2 py-1 text-[11px] text-zinc-200 disabled:opacity-50">
                    <option v-for="mode in cap.subtitle_modes" :key="mode" :value="mode">
                      {{ t(`uploads.subtitleModes.${mode}`) }}
                    </option>
                  </select>
                  <select v-model="perPlatformConfig[cap.platform].visibility"
                    :aria-label="platformLabel(cap.platform) + ' ' + t('uploads.dialog.visibilityLabel')"
                    @change="perPlatformConfig[cap.platform].scheduled_at = ''"
                    class="rounded-lg border border-zinc-700 bg-zinc-950 px-2 py-1 text-[11px] text-zinc-200">
                    <option v-for="vis in cap.visibilities" :key="vis" :value="vis">
                      {{ t(`uploads.visibilities.${vis}`) }}
                    </option>
                  </select>
                  <input v-if="perPlatformConfig[cap.platform].visibility === 'scheduled'"
                    v-model="perPlatformConfig[cap.platform].scheduled_at" type="datetime-local"
                    :aria-label="platformLabel(cap.platform) + ' ' + t('uploads.dialog.scheduledAtLabel') + ' ' + timeZone"
                    class="rounded-lg border border-zinc-700 bg-zinc-950 px-2 py-1 text-[11px] text-zinc-200" />
                </div>
              </div>
            </div>
            <div class="rounded-lg border border-indigo-500/30 bg-indigo-500/10 px-3 py-2 text-[11px] leading-relaxed text-indigo-200">
              {{ t('uploads.dialog.autoModeHint') }}
            </div>
          </template>
        </section>

        <!-- Step 3: LLM & Metadata -->
        <section class="space-y-3 rounded-xl border border-zinc-800 bg-zinc-950/50 p-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-medium text-zinc-200">{{ t('uploads.dialog.stepMetadata') }}</span>
            <button v-if="workflowMode === 'preview'" type="button"
              :disabled="!selectedVideoId || generating || !sources?.llm?.configured || !readinessMap[selectedPlatform]?.ready"
              @click="generateWithLlm"
              class="inline-flex items-center gap-1.5 rounded-lg bg-fuchsia-500/20 px-3 py-1.5 text-xs font-medium text-fuchsia-300 hover:bg-fuchsia-500/30 disabled:opacity-40">
              <span>✨</span>
              <span>{{ generating ? t('uploads.dialog.generatingBtn') : t('uploads.dialog.generateBtn') }}</span>
            </button>
          </div>

          <div v-if="sources && !sources.llm?.configured" class="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-300">
            {{ t('uploads.dialog.llmNotConfigured') }}
          </div>

          <div class="grid gap-3 sm:grid-cols-2">
            <label class="space-y-1">
              <span class="text-zinc-400">{{ t('uploads.dialog.llmProviderLabel') }}</span>
              <select v-model="llmProvider"
                class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200">
                <option value="">{{ t('uploads.dialog.llmAuto') }}</option>
                <option value="openai" :disabled="!sources?.llm?.openai_configured">OpenAI</option>
                <option value="volc" :disabled="!sources?.llm?.volc_configured">Volcengine Agent Plan</option>
              </select>
            </label>
            <label class="space-y-1">
              <span class="text-zinc-400">{{ t('uploads.dialog.customPromptLabel') }}</span>
              <input v-model="customPrompt" :placeholder="t('uploads.dialog.customPromptPlaceholder')"
                class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 placeholder-zinc-600 focus:border-indigo-500 focus:outline-none" />
            </label>
          </div>

          <p v-if="generateError" class="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-red-300">
            {{ generateError }}
          </p>

          <div v-if="workflowMode === 'preview'" class="space-y-3 pt-1">
            <label class="block space-y-1">
              <span class="flex justify-between text-zinc-400">
                <span>{{ t('uploads.monitor.titleLabel') }}</span>
                <span class="font-mono text-[10px]" :class="metaForm.title.length > (activeCap?.title_max_len || 80) ? 'text-red-400' : 'text-zinc-500'">
                  {{ metaForm.title.length }} / {{ activeCap?.title_max_len || 80 }}
                </span>
              </span>
              <input v-model="metaForm.title" :maxlength="activeCap?.title_max_len || 100"
                class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 focus:border-indigo-500 focus:outline-none" />
            </label>

            <div class="grid gap-3 sm:grid-cols-2">
              <label class="space-y-1">
                <span class="text-zinc-400">{{ t('uploads.monitor.categoryLabel') }}</span>
                <select v-model="metaForm.category_id"
                  @change="metaForm.category_name = (activeCap?.categories || []).find(c => c.id === metaForm.category_id)?.name || ''"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200">
                  <option v-for="cat in (activeCap?.categories || [])" :key="cat.id" :value="cat.id">
                    {{ catLabel(cat) }}
                  </option>
                </select>
              </label>

              <label class="space-y-1">
                <span class="text-zinc-400">{{ t('uploads.monitor.tagsLabel') }}</span>
                <input v-model="metaForm.tagsText" placeholder="AI, Tech, Tutorial"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 placeholder-zinc-600 focus:border-indigo-500 focus:outline-none" />
              </label>
            </div>

            <div v-if="activeCap?.supports_copyright" class="grid gap-3 sm:grid-cols-2">
              <label class="space-y-1">
                <span class="text-zinc-400">{{ t('uploads.monitor.copyrightLabel') }}</span>
                <select v-model.number="metaForm.copyright"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200">
                  <option :value="2">{{ t('settings.uploadBiliCopyrightRepost') }}</option>
                  <option :value="1">{{ t('settings.uploadBiliCopyrightOriginal') }}</option>
                </select>
              </label>
              <label v-if="metaForm.copyright === 2" class="space-y-1">
                <span class="text-zinc-400">{{ t('uploads.monitor.sourceUrlLabel') }}</span>
                <input v-model="metaForm.source_url"
                  class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 focus:border-indigo-500 focus:outline-none" />
              </label>
            </div>

            <label class="block space-y-1">
              <span class="flex justify-between text-zinc-400">
                <span>{{ t('uploads.monitor.descLabel') }}</span>
                <span class="font-mono text-[10px] text-zinc-500">
                  {{ metaForm.description.length }} / {{ activeCap?.description_max_len || 2000 }}
                </span>
              </span>
              <textarea v-model="metaForm.description" rows="4" :maxlength="activeCap?.description_max_len || 5000"
                class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-2 text-xs text-zinc-200 focus:border-indigo-500 focus:outline-none"></textarea>
            </label>

            <div v-if="metaForm.summary_notes" class="rounded-lg bg-zinc-900/70 px-3 py-2 text-[11px] text-zinc-400">
              <span class="font-medium text-zinc-300">{{ t('uploads.monitor.summaryNotesLabel') }}:</span> {{ metaForm.summary_notes }}
            </div>
          </div>
        </section>

        <section v-if="sources && platformsMeta.length" class="space-y-2 break-words rounded-xl border border-zinc-700 p-3" aria-live="polite">
          <h3 class="font-medium">{{ t('uploads.dialog.review') }}</h3>
          <p>#{{ selectedVideoId }} · {{ selectedVideo?.title }} · {{ selectedLoc?.has_dub ? t('uploads.dialog.dubVersion') + ' #' + selectedLoc.id : t('uploads.dialog.originalVideo') }} · {{ languageLabel(language) }}</p>
          <p v-if="!sources.video?.file_exists" class="text-red-400">{{ t('videoDetail.fileMissing') }}</p>
          <div v-for="row in targets" :key="row.pid" class="space-y-1 border-t border-zinc-800 pt-2">
            <div class="flex flex-wrap items-center gap-2">
              <b>{{ platformLabel(row.pid) }}</b>
              <span>{{ row.account?.nickname || t('uploads.dialog.accountUnknown') }} · {{ t('uploads.account.' + (row.account?.account_source || 'none')) }}</span>
              <button type="button" :disabled="!!checking || submitting" @click="checkAccount(row.pid)" class="text-indigo-400 underline">
                {{ checking === row.pid ? t('settings.checkingLogin') : t('settings.checkUploadLogin') }}
              </button>
            </div>
            <p v-if="!row.account?.ready" class="text-amber-300">{{ row.account?.live_message || row.account?.issues?.join(' · ') || t('uploads.dialog.notReadyBadge') }}</p>
            <p v-if="row.visibility" :class="['scheduled','public'].includes(row.visibility) ? 'font-medium text-amber-300' : ''">
              {{ t('uploads.visibilities.' + row.visibility) }} · {{ t('uploads.subtitleModes.' + row.subtitle) }}
              <span v-if="row.subtitle !== 'none'">#{{ resolvedSubtitleId || selectedLoc?.id }}</span>
              <span v-if="row.visibility === 'scheduled'"> · {{ t('uploads.dialog.futurePublic') }} {{ localDateTime(row.when).replace('T', ' ') }} ({{ timeZone }})</span>
            </p>
          </div>
        </section>
        <p v-if="submitError" class="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-red-300">
          {{ submitError }}
        </p>
      </div>

      <!-- Footer -->
      <div class="flex items-center justify-end gap-2 border-t border-zinc-800 px-5 py-3.5">
        <button type="button" :disabled="submitting" @click="close"
          class="rounded-lg border border-zinc-700 px-3.5 py-1.5 text-xs text-zinc-300 hover:border-zinc-500">
          {{ t('optionsDialog.cancel') }}
        </button>
        <button type="button" :disabled="!canSubmit" @click="submit"
          class="rounded-lg bg-indigo-500 px-4 py-1.5 text-xs font-medium text-white hover:bg-indigo-400 disabled:opacity-40">
          {{ submitting
            ? t('uploads.dialog.submitting')
            : (workflowMode === 'preview'
              ? t('uploads.dialog.submitSingle')
              : t('uploads.dialog.submitBatch', { n: selectedPlatforms.length })) }}
        </button>
      </div>
    </div>
  </dialog>
</template>
