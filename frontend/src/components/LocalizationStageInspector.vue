<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api } from '../api.js'
import { fmtDuration, fmtSize, languageLabel } from '../format.js'
import { t } from '../i18n.js'
import { REVISE_TEXT_MAX, textState, voiceState } from '../localizationRevise.js'

const props = defineProps({
  batch: { type: Object, required: true },
  selectedTask: { type: Object, default: null },
  scope: { type: String, required: true }, // 'shared' | 'language'
  stage: { type: String, required: true },
  // Draft revision state owned by the parent view: { editable, blockReason, draft }
  revision: { type: Object, default: () => ({ editable: false, blockReason: '', draft: null }) },
})
const emit = defineEmits(['seek', 'play-dub', 'set-text', 'set-voice'])

const cueOnlyReplaced = ref(false)
const editingCues = ref(new Set())
const voiceOpen = ref({})
const voiceQuery = ref({})
const previewKey = ref('')

// Only editable while the loaded stage data belongs to the selected task, so a stale
// previous-task response can never write base values into the new task's draft.
const detailMatchesTask = computed(() => detail.value?.task_id === props.selectedTask?.id)
const canEdit = computed(() =>
  !!props.revision?.editable && props.scope === 'language' && !loading.value && detailMatchesTask.value,
)
// Per-view UI state is keyed by cue/speaker ids that can repeat across tasks.
watch(() => props.selectedTask?.id, () => {
  editingCues.value = new Set()
  voiceOpen.value = {}
  voiceQuery.value = {}
  previewKey.value = ''
  cueOnlyReplaced.value = false
})
const textDraft = (cueId) => props.revision?.draft?.text?.[cueId]
const voiceDraft = (spId) => props.revision?.draft?.voice?.[spId]
function currentCueText(cue) {
  const d = textDraft(cue.id)
  return d ? d.value : (cue.translated_text ?? '')
}
function cueTextState(cue) {
  const d = textDraft(cue.id)
  return d ? textState(d) : 'same'
}
function cueUnsaved(cue) {
  const st = cueTextState(cue)
  return st !== 'same'
}
function toggleCueEdit(cue) {
  const next = new Set(editingCues.value)
  if (next.has(cue.id)) next.delete(cue.id)
  else next.add(cue.id)
  editingCues.value = next
}
function onCueInput(cue, value) {
  emit('set-text', cue.id, value, cue.translated_text ?? '')
}
function restoreSuggestion(cue) {
  emit('set-text', cue.id, cue.compliance.suggested_text ?? '', cue.translated_text ?? '')
}
function resetCue(cue) {
  emit('set-text', cue.id, null, cue.translated_text ?? '')
}
function textErrorText(state) {
  if (state === 'empty') return t('localization.revise.textEmpty')
  if (state === 'long') return t('localization.revise.textTooLong', { max: REVISE_TEXT_MAX })
  return ''
}

function voiceOptions(sp) {
  const opts = stageData.value?.voice_options || []
  const q = (voiceQuery.value[sp.id] || '').trim().toLowerCase()
  if (!q) return opts
  return opts.filter(o => `${o.name || ''} ${o.id || ''}`.toLowerCase().includes(q))
}
function voiceNameOf(id) {
  const o = (stageData.value?.voice_options || []).find(v => v.id === id)
  return o?.name || id
}
function toggleVoicePanel(sp) {
  voiceOpen.value = { ...voiceOpen.value, [sp.id]: !voiceOpen.value[sp.id] }
}
function chooseVoice(sp, opt) {
  emit('set-voice', sp.id, opt.id === sp.voice_id ? null : opt.id, sp.voice_id)
}
function clearVoice(sp) {
  emit('set-voice', sp.id, null, sp.voice_id)
}
function togglePreview(sp, opt) {
  const key = `${sp.id}:${opt.id}`
  previewKey.value = previewKey.value === key ? '' : key
}

const loading = ref(false)
const loadError = ref('')
const detail = ref(null)
const cueQuery = ref('')

// Frame lightbox native <dialog>
const lightboxDialog = ref(null)
const lightboxItem = ref(null) // { url, speakerLabel, tsMs }

// Track audio elements for mutual-exclusion playback
const audioEls = new Set()
function registerAudio(el) {
  if (el) audioEls.add(el)
}
function onAudioPlay(e) {
  for (const el of audioEls) {
    if (el !== e.target && !el.paused) {
      el.pause()
    }
  }
}
onBeforeUnmount(() => {
  for (const el of audioEls) el.pause()
  audioEls.clear()
})

const refreshKey = computed(() => {
  if (!props.batch || !props.stage) return ''
  if (props.scope === 'shared') {
    const st = props.batch.shared_steps?.[props.stage] || {}
    return `s:${props.batch.id}:${props.stage}:${props.batch.shared_stage}:${st.finished_at || ''}:${st.current ?? ''}:${st.phase || ''}:${st.segment ?? ''}`
  }
  const task = props.selectedTask
  if (!task) return ''
  const st = task.steps?.[props.stage] || {}
  return `l:${props.batch.id}:${task.id}:${props.stage}:${task.status}:${task.stage}:${st.finished_at || ''}:${st.current || ''}`
})

let fetchSeq = 0
watch(refreshKey, async (key) => {
  if (!key) {
    detail.value = null
    return
  }
  const seq = ++fetchSeq
  if (!detail.value || detail.value.stage !== props.stage || detail.value.task_id !== props.selectedTask?.id) {
    loading.value = true
  }
  loadError.value = ''
  try {
    const res = props.scope === 'shared'
      ? await api.getSharedStageDetail(props.batch.id, props.stage)
      : await api.getLanguageStageDetail(props.batch.id, props.selectedTask.id, props.stage)
    if (seq === fetchSeq) detail.value = res
  } catch (e) {
    if (seq === fetchSeq) loadError.value = e.message
  } finally {
    if (seq === fetchSeq) loading.value = false
  }
}, { immediate: true })

const stageData = computed(() => detail.value?.data || {})

function fmtMs(ms) {
  const s = Math.max(0, Number(ms) || 0) / 1000
  const m = Math.floor(s / 60)
  const rem = (s % 60).toFixed(1).padStart(4, '0')
  return `${String(m).padStart(2, '0')}:${rem}`
}

function stepDuration(step) {
  if (!step?.started_at) return ''
  const end = step.finished_at ? Date.parse(step.finished_at) : Date.now()
  const sec = Math.max(0, Math.round((end - Date.parse(step.started_at)) / 1000))
  return `${sec}s`
}

const filteredCues = computed(() => {
  const cues = stageData.value?.cues || []
  const q = cueQuery.value.trim().toLowerCase()
  if (!q) return cues
  return cues.filter(c =>
    (c.text || '').toLowerCase().includes(q)
    || (c.source_text || '').toLowerCase().includes(q)
    || (c.translated_text || '').toLowerCase().includes(q)
    || (c.speaker || '').toLowerCase().includes(q)
    || (c.role_label || '').toLowerCase().includes(q),
  )
})

const compliancePolicy = computed(() => stageData.value?.language_compliance || null)
const replacedCount = computed(() => (stageData.value?.cues || []).filter(c => c.compliance).length)
const translateCues = computed(() => {
  const q = cueQuery.value.trim().toLowerCase()
  return (stageData.value?.cues || []).filter((c) => {
    if (cueOnlyReplaced.value && !c.compliance) return false
    if (!q) return true
    const cp = c.compliance || {}
    return [c.source_text, c.translated_text, c.speaker, c.role_label, cp.original_text, cp.suggested_text, cp.reason]
      .some(v => (v || '').toLowerCase().includes(q))
  })
})

function openLightbox(url, speakerLabel, tsMs) {
  lightboxItem.value = { url, speakerLabel, tsMs }
  lightboxDialog.value?.showModal()
}
function closeLightbox() {
  lightboxDialog.value?.close()
}
function handleLightboxClose() {
  if (lightboxDialog.value) lightboxDialog.value.returnValue = ''
  lightboxItem.value = null
}
function onLightboxPointerUp(e) {
  if (e.target === lightboxDialog.value) {
    const r = lightboxDialog.value.getBoundingClientRect()
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) {
      closeLightbox()
    }
  }
}

const phaseText = computed(() => {
  const step = detail.value?.step
  if (!step?.phase) return ''
  const key = `localization.phases.${step.phase}`
  const text = t(key, { segment: step.segment ?? '' })
  return text === key ? '' : text
})

function genderText(g) {
  return t(`localization.inspector.genderMap.${g || 'unknown'}`)
}
function ageText(a) {
  return t(`localization.inspector.ageMap.${a || 'unknown'}`)
}
function pitchText(p) {
  return t(`localization.inspector.pitchMap.${p || 'medium'}`)
}
function confText(c) {
  return t(`localization.inspector.confidenceMap.${c || 'low'}`)
}
</script>

<template>
  <section class="vh-stage-fade rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 space-y-4">
    <!-- Inspector Header -->
    <div class="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800/80 pb-3">
      <div class="flex flex-wrap items-center gap-2">
        <span class="rounded-md bg-indigo-500/15 px-2 py-0.5 text-xs font-medium text-indigo-300">
          {{ scope === 'shared' ? t('localization.sharedUsedOnce') : languageLabel(selectedTask?.language) }}
        </span>
        <h3 class="text-sm font-semibold text-zinc-100">
          {{ t(`localization.stages.${stage}`) }}
        </h3>
        <span v-if="detail?.step?.reused" class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[11px] text-emerald-300">
          {{ t('localization.inspector.reusedCache') }}
        </span>
        <span v-else-if="detail?.available && detail?.step?.finished_at" class="rounded-full bg-zinc-800 px-2 py-0.5 text-[11px] text-zinc-400">
          {{ t('localization.inspector.freshRun') }} · {{ stepDuration(detail.step) }}
        </span>
      </div>
      <div v-if="detail?.step?.total" class="text-xs font-mono text-zinc-400">
        {{ t('localization.stepCount', {
          current: detail.step.current ?? 0,
          total: detail.step.total,
          unit: t(`localization.units.${detail.step.unit || 'cues'}`),
        }) }}
      </div>
    </div>

    <p v-if="loadError" role="alert" class="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
      {{ loadError }}
    </p>
    <p v-else-if="detail?.error" role="alert" class="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
      {{ detail.error }}
    </p>

    <div v-if="loading && !detail" class="py-6 text-center text-xs text-zinc-400">
      {{ t('common.loading') }}
    </div>

    <div v-else-if="detail && !detail.available" class="rounded-xl border border-dashed border-zinc-800 bg-zinc-950/40 px-4 py-6 text-center text-xs text-zinc-400">
      <div v-if="phaseText" class="mb-1 text-indigo-300">
        {{ phaseText }}
      </div>
      {{ t('localization.noStageDetail') }}
    </div>

    <!-- 1. SOURCE STAGE -->
    <template v-else-if="stage === 'source' && detail?.available">
      <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.duration') }}</div>
          <div class="mt-1 font-mono text-sm font-semibold text-zinc-200">{{ fmtDuration((stageData.duration_ms || 0) / 1000) }}</div>
        </div>
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.sourceLanguage') }}</div>
          <div class="mt-1 text-sm font-semibold text-zinc-200">
            {{ stageData.source_language === 'auto' ? t('localization.automatic') : languageLabel(stageData.source_language) }}
          </div>
        </div>
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.audioTrackUsed') }}</div>
          <div class="mt-1 font-mono text-xs text-zinc-200">
            #{{ stageData.selected_audio_stream?.index ?? 0 }} · {{ languageLabel(stageData.selected_audio_stream?.lang || 'und') }}
          </div>
        </div>
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.librarySubCount') }} / {{ t('localization.inspector.embeddedSubCount') }}</div>
          <div class="mt-1 font-mono text-sm text-zinc-200">
            {{ (stageData.available_subtitles || []).length }} / {{ (stageData.embedded_subtitles || []).length }}
          </div>
        </div>
      </div>
      <div class="flex flex-wrap gap-2 text-xs">
        <span class="rounded-full bg-zinc-800 px-2.5 py-1 text-zinc-300">
          {{ stageData.visual_speaker_analysis ? t('localization.visualEnabledBadge') : t('localization.audioOnlyBadge') }}
        </span>
        <span v-for="(val, key) in (stageData.providers || {})" :key="key" v-show="val"
          class="rounded-full bg-zinc-800 px-2.5 py-1 font-mono text-zinc-400">
          {{ key }}: {{ val }}
        </span>
      </div>
    </template>

    <!-- 2. SEPARATE STAGE -->
    <template v-else-if="stage === 'separate' && detail?.available">
      <p class="text-xs text-zinc-400">{{ t('localization.inspector.playStemHint') }}</p>
      <div class="grid gap-3 md:grid-cols-2">
        <div class="rounded-xl border border-zinc-800 bg-zinc-950/50 p-3.5 space-y-2">
          <div class="flex items-center justify-between gap-2 text-xs">
            <span class="font-medium text-indigo-300">{{ t('localization.inspector.dialogueStem') }}</span>
            <span v-if="stageData.dialogue_size" class="font-mono text-zinc-500">{{ fmtSize(stageData.dialogue_size) }}</span>
          </div>
          <audio
            v-if="stageData.dialogue_preview_url"
            :ref="registerAudio"
            controls
            preload="metadata"
            :src="stageData.dialogue_preview_url"
            @play="onAudioPlay"
            class="h-9 w-full"
          />
          <div v-else class="text-xs text-zinc-500">—</div>
        </div>
        <div class="rounded-xl border border-zinc-800 bg-zinc-950/50 p-3.5 space-y-2">
          <div class="flex items-center justify-between gap-2 text-xs">
            <span class="font-medium text-emerald-300">{{ t('localization.inspector.backgroundStem') }}</span>
            <span v-if="stageData.background_size" class="font-mono text-zinc-500">{{ fmtSize(stageData.background_size) }}</span>
          </div>
          <audio
            v-if="stageData.background_preview_url"
            :ref="registerAudio"
            controls
            preload="metadata"
            :src="stageData.background_preview_url"
            @play="onAudioPlay"
            class="h-9 w-full"
          />
          <div v-else class="text-xs text-zinc-500">—</div>
        </div>
      </div>
    </template>

    <!-- 3. RECOGNIZE STAGE -->
    <template v-else-if="stage === 'recognize' && detail?.available">
      <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
        <div class="flex flex-wrap items-center gap-3 text-zinc-400">
          <span>{{ t('localization.inspector.sourceLanguage') }}: <strong class="text-zinc-200">{{ languageLabel(stageData.detected_language) }}</strong></span>
          <span>{{ t('localization.inspector.model') }}: <code class="font-mono text-zinc-300">{{ stageData.model }}</code></span>
          <span>{{ t('localization.inspector.cueCount') }}: <strong class="font-mono text-zinc-200">{{ stageData.cue_count }}</strong></span>
          <span>{{ t('localization.inspector.speechTotal') }}: <strong class="font-mono text-zinc-200">{{ fmtDuration((stageData.total_speech_ms || 0) / 1000) }}</strong></span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <a v-if="stageData.source_srt_url" :href="stageData.source_srt_url" download="source.srt"
            class="rounded-lg border border-zinc-700 px-2.5 py-1 text-xs text-zinc-300 hover:border-indigo-500/60">
            {{ t('localization.downloadFile', { format: 'SRT' }) }}
          </a>
          <a v-if="stageData.source_vtt_url" :href="stageData.source_vtt_url" download="source.vtt"
            class="rounded-lg border border-zinc-700 px-2.5 py-1 text-xs text-zinc-300 hover:border-indigo-500/60">
            {{ t('localization.downloadFile', { format: 'VTT' }) }}
          </a>
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2">
        <input
          v-model="cueQuery"
          type="search"
          :placeholder="t('localization.inspector.searchCues')"
          class="min-h-8 w-64 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-xs text-zinc-200 placeholder-zinc-500 focus:border-indigo-500 focus:outline-none"
        />
        <span class="text-[11px] text-zinc-500">{{ t('localization.inspector.jumpToVideo') }}</span>
      </div>

      <div tabindex="0" role="region" :aria-label="t('localization.stages.recognize')"
        class="vh-table-region max-h-96 overflow-y-auto border border-zinc-800 bg-zinc-950/50">
        <table class="vh-table text-left text-xs">
          <thead class="bg-zinc-900 text-zinc-400">
            <tr>
              <th class="px-3 py-2 font-medium w-28">{{ t('localization.inspector.colTime') }}</th>
              <th class="px-3 py-2 font-medium w-24">{{ t('localization.inspector.colSpeaker') }}</th>
              <th class="px-3 py-2 font-medium">{{ t('localization.inspector.colOriginal') }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-zinc-800/70">
            <tr v-for="cue in filteredCues" :key="cue.id" class="hover:bg-zinc-800/40">
              <td class="px-3 py-2 font-mono">
                <button type="button" @click="emit('seek', cue.start_ms)"
                  class="text-indigo-400 hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400">
                  {{ fmtMs(cue.start_ms) }}
                </button>
              </td>
              <td class="px-3 py-2 font-mono text-zinc-400">{{ cue.speaker || '—' }}</td>
              <td class="px-3 py-2 text-zinc-200">{{ cue.text }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>

    <!-- 4. IDENTIFY SPEAKERS STAGE (Multimodal cards) -->
    <template v-else-if="stage === 'identify_speakers' && detail?.available">
      <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
        <div class="flex flex-wrap items-center gap-2">
          <span v-if="stageData.method && t(`localization.speakerMethods.${stageData.method}`) !== `localization.speakerMethods.${stageData.method}`"
            class="text-zinc-300">
            {{ t(`localization.speakerMethods.${stageData.method}`) }}
          </span>
          <span class="rounded-full bg-indigo-500/15 px-2 py-0.5 text-[11px] text-indigo-300">
            {{ stageData.visual_enabled ? t('localization.visualEnabledBadge') : t('localization.audioOnlyBadge') }}
          </span>
          <span v-if="stageData.vision_model" class="rounded bg-zinc-800 px-2 py-0.5 font-mono text-[11px] text-zinc-400">
            vision: {{ stageData.vision_model }}
          </span>
          <span v-if="stageData.audio_model" class="rounded bg-zinc-800 px-2 py-0.5 font-mono text-[11px] text-zinc-400">
            audio: {{ stageData.audio_model }}
          </span>
        </div>
        <span class="text-zinc-400">{{ t('localization.speakerTotal', { count: (stageData.speakers || []).length }) }}</span>
      </div>

      <p v-if="stageData.vision_fallback_reason" class="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-300">
        {{ t('localization.speakerFallbackNotice', { reason: stageData.vision_fallback_reason }) }}
      </p>

      <div class="grid gap-3 md:grid-cols-2">
        <article
          v-for="(sp, idx) in (stageData.speakers || [])"
          :key="sp.id || idx"
          class="rounded-xl border border-zinc-800 bg-zinc-950/60 p-4 space-y-3"
        >
          <div class="flex items-start justify-between gap-2">
            <div>
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-sm font-semibold text-zinc-100">{{ sp.role_label || sp.id }}</span>
                <span class="rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-[10px] text-zinc-400">{{ sp.id }}</span>
                <span class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                  :class="sp.on_screen_speaker === false ? 'bg-amber-500/15 text-amber-300' : 'bg-emerald-500/15 text-emerald-300'">
                  {{ sp.on_screen_speaker === false ? t('localization.inspector.offScreen') : t('localization.inspector.onScreen') }}
                </span>
              </div>
              <div class="mt-1 flex flex-wrap gap-1.5 text-[11px]">
                <span class="rounded bg-indigo-500/15 px-2 py-0.5 text-indigo-300">
                  {{ genderText(sp.gender) }} ({{ confText(sp.gender_confidence) }})
                </span>
                <span class="rounded bg-zinc-800 px-2 py-0.5 text-zinc-200">
                  {{ ageText(sp.age_group) }} · {{ sp.approximate_age || '—' }}
                </span>
                <span v-if="sp.accent_or_dialect" class="rounded bg-zinc-800 px-2 py-0.5 text-zinc-300">
                  {{ sp.accent_or_dialect }}
                </span>
                <span class="rounded bg-zinc-800 px-2 py-0.5 text-zinc-300">
                  {{ pitchText(sp.pitch) }} · {{ sp.timbre || '—' }}
                </span>
                <span v-if="sp.speaking_style" class="rounded bg-zinc-800 px-2 py-0.5 text-zinc-400">
                  {{ sp.speaking_style }}
                </span>
              </div>
            </div>
            <span class="shrink-0 font-mono text-xs text-zinc-400">
              {{ t('localization.cueTotal', { count: sp.cue_count || 0 }) }}
            </span>
          </div>

          <!-- Sampled Video Frames -->
          <div v-if="sp.sample_frame_urls?.length" class="space-y-1.5">
            <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.sampledFrames') }}</div>
            <div class="flex flex-wrap gap-2">
              <button
                v-for="(frameUrl, fIdx) in sp.sample_frame_urls"
                :key="frameUrl"
                type="button"
                @click="openLightbox(frameUrl, sp.role_label || sp.id, sp.frame_timestamps_ms?.[fIdx])"
                class="vh-media-frame group relative overflow-hidden rounded-lg border border-zinc-700 hover:border-indigo-400 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400"
              >
                <img :src="frameUrl" :alt="`${sp.role_label || sp.id} #${fIdx + 1}`" class="h-20 w-36 object-cover" />
                <span v-if="sp.frame_timestamps_ms?.[fIdx] != null"
                  class="vh-media-badge absolute bottom-1 right-1 rounded bg-black/75 px-1.5 py-0.5 font-mono text-[10px] text-zinc-100">
                  {{ fmtMs(sp.frame_timestamps_ms[fIdx]) }}
                </span>
              </button>
            </div>
          </div>

          <!-- Source Dialogue Clip -->
          <div v-if="sp.sample_audio_url" class="space-y-1">
            <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.sampleAudio') }}</div>
            <audio :ref="registerAudio" controls preload="metadata" :src="sp.sample_audio_url" @play="onAudioPlay" class="h-8 w-full" />
          </div>

          <!-- Sample Lines -->
          <div v-if="sp.sample_lines?.length" class="space-y-1 text-[11px]">
            <div class="text-zinc-500">{{ t('localization.inspector.sampleLines') }}</div>
            <ul class="space-y-1 text-zinc-300">
              <li v-for="line in sp.sample_lines" :key="line.id" class="flex gap-2">
                <button type="button" @click="emit('seek', line.start_ms)" class="shrink-0 font-mono text-indigo-400 hover:underline">
                  {{ fmtMs(line.start_ms) }}
                </button>
                <span class="line-clamp-2">{{ line.text }}</span>
              </li>
            </ul>
          </div>

          <!-- Collapsible Multimodal Evidence -->
          <details class="rounded-lg border border-zinc-800/80 bg-zinc-900/50 px-3 py-2 text-[11px]">
            <summary class="cursor-pointer select-none text-zinc-400 hover:text-zinc-200">
              {{ t('localization.inspector.evidenceToggle') }}
            </summary>
            <dl class="mt-2 space-y-1.5 text-zinc-300">
              <div><dt class="inline text-zinc-500">{{ t('localization.inspector.visualEvidence') }}：</dt><dd class="inline">{{ sp.visual_evidence || '—' }}</dd></div>
              <div><dt class="inline text-zinc-500">{{ t('localization.inspector.audioEvidence') }}：</dt><dd class="inline">{{ sp.audio_evidence || '—' }}</dd></div>
              <div><dt class="inline text-zinc-500">{{ t('localization.inspector.asrEvidence') }}：</dt><dd class="inline">{{ sp.asr_evidence || '—' }}</dd></div>
            </dl>
          </details>
        </article>
      </div>
    </template>

    <!-- 5. TRANSLATE STAGE -->
    <template v-else-if="stage === 'translate' && detail?.available">
      <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
        <div class="flex flex-wrap items-center gap-3 text-zinc-400">
          <span>{{ t('localization.inspector.model') }}: <code class="font-mono text-zinc-300">{{ stageData.model }}</code> ({{ stageData.provider }})</span>
          <span>{{ t('localization.inspector.cueCount') }}: <strong class="font-mono text-zinc-200">{{ stageData.cue_count }}</strong></span>
        </div>
        <input
          v-model="cueQuery"
          type="search"
          :placeholder="t('localization.inspector.searchCues')"
          class="min-h-8 w-60 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-xs text-zinc-200 placeholder-zinc-500 focus:border-indigo-500 focus:outline-none"
        />
      </div>

      <!-- Language compliance policy + replacement summary -->
      <div v-if="compliancePolicy" class="space-y-2 rounded-lg border border-indigo-500/30 bg-indigo-500/5 px-3 py-2.5 text-xs">
        <div class="flex flex-wrap items-center gap-2">
          <span class="font-medium text-indigo-300">{{ t('localization.compliance.policyTitle') }}</span>
          <span v-if="compliancePolicy.audience" class="rounded bg-zinc-800 px-2 py-0.5 text-zinc-200">
            {{ t('localization.compliance.policyAudience') }}: {{ t(`localization.compliance.audienceMap.${compliancePolicy.audience}`) }}
          </span>
          <span v-if="compliancePolicy.region" class="rounded bg-zinc-800 px-2 py-0.5 text-zinc-200">
            {{ t('localization.compliance.policyRegion') }}: {{ compliancePolicy.region }}
          </span>
          <span class="font-mono text-zinc-300">{{ t('localization.compliance.records', { count: replacedCount }) }}</span>
          <label class="ml-auto flex cursor-pointer items-center gap-1.5 text-zinc-300">
            <input v-model="cueOnlyReplaced" type="checkbox" class="accent-indigo-500" />
            {{ t('localization.compliance.onlyReplaced') }}
          </label>
        </div>
        <p class="text-[11px] text-zinc-500">{{ t('localization.compliance.disclaimer') }}</p>
        <p v-if="!replacedCount" class="text-[11px] text-zinc-400">{{ t('localization.compliance.none') }}</p>
        <p v-if="replacedCount && !canEdit && revision?.blockReason" class="text-[11px] text-amber-300">{{ revision.blockReason }}</p>
      </div>

      <div tabindex="0" role="region" :aria-label="t('localization.stages.translate')"
        class="vh-table-region max-h-96 overflow-y-auto border border-zinc-800 bg-zinc-950/50">
        <table class="vh-table text-left text-xs">
          <thead class="bg-zinc-900 text-zinc-400">
            <tr>
              <th class="px-3 py-2 font-medium w-24">{{ t('localization.inspector.colTime') }}</th>
              <th class="px-3 py-2 font-medium w-24">{{ t('localization.inspector.colSpeaker') }}</th>
              <th class="px-3 py-2 font-medium">{{ t('localization.inspector.colOriginal') }}</th>
              <th class="px-3 py-2 font-medium">{{ t('localization.inspector.colTranslated') }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-zinc-800/70">
            <tr v-for="cue in translateCues" :key="cue.id" class="align-top hover:bg-zinc-800/40">
              <td class="px-3 py-2 font-mono">
                <button type="button" @click="emit('seek', cue.start_ms)" class="text-indigo-400 hover:underline">
                  {{ fmtMs(cue.start_ms) }}
                </button>
              </td>
              <td class="px-3 py-2 text-zinc-400">{{ cue.role_label || cue.speaker || '—' }}</td>
              <td class="px-3 py-2 text-zinc-400">{{ cue.source_text }}</td>
              <td class="px-3 py-2 text-zinc-100">
                <template v-if="cue.compliance">
                  <div class="mb-1 flex flex-wrap items-center gap-1.5 text-[10px]">
                    <span class="rounded bg-indigo-500/15 px-1.5 py-0.5 text-indigo-300">
                      {{ t(`localization.compliance.basis.${cue.compliance.basis || 'both'}`) }}
                    </span>
                    <span v-if="cue.compliance.edited" class="rounded bg-emerald-500/15 px-1.5 py-0.5 text-emerald-300">
                      {{ t('localization.compliance.manualBadge') }}
                    </span>
                    <span v-if="cueUnsaved(cue)" class="rounded bg-amber-500/15 px-1.5 py-0.5 text-amber-300">
                      {{ t('localization.compliance.unsavedBadge') }}
                    </span>
                  </div>
                  <div class="text-[11px] text-zinc-500">
                    {{ t('localization.compliance.originalText') }}：<span class="line-through decoration-zinc-600">{{ cue.compliance.original_text }}</span>
                  </div>
                  <div class="mt-0.5">
                    <span class="text-[11px] text-zinc-500">{{ t('localization.compliance.replacedText') }}：</span>{{ cue.translated_text }}
                  </div>
                  <div v-if="cue.compliance.reason" class="mt-0.5 text-[11px] text-zinc-400">
                    {{ t('localization.compliance.reason') }}：{{ cue.compliance.reason }}
                  </div>
                  <div v-if="cue.compliance.edited && cue.compliance.suggested_text" class="mt-0.5 text-[11px] text-zinc-500">
                    {{ t('localization.compliance.modelSuggestion') }}：{{ cue.compliance.suggested_text }}
                  </div>
                  <div v-if="canEdit" class="mt-1.5 space-y-1.5">
                    <div class="flex flex-wrap items-center gap-1.5">
                      <button type="button" @click="toggleCueEdit(cue)" :aria-expanded="editingCues.has(cue.id)"
                        class="rounded border border-zinc-700 px-2 py-0.5 text-[11px] text-zinc-300 hover:border-indigo-500/60">
                        {{ t('localization.revise.editText') }}
                      </button>
                      <button v-if="(cue.compliance.suggested_text ?? '') !== currentCueText(cue)" type="button" @click="restoreSuggestion(cue)"
                        class="rounded border border-zinc-700 px-2 py-0.5 text-[11px] text-zinc-300 hover:border-indigo-500/60">
                        {{ t('localization.compliance.restoreSuggestion') }}
                      </button>
                      <button v-if="textDraft(cue.id)" type="button" @click="resetCue(cue)"
                        class="rounded border border-zinc-700 px-2 py-0.5 text-[11px] text-zinc-400 hover:border-zinc-500">
                        {{ t('localization.revise.reset') }}
                      </button>
                    </div>
                    <template v-if="editingCues.has(cue.id) || textDraft(cue.id)">
                      <textarea
                        :value="currentCueText(cue)"
                        rows="2"
                        :aria-label="t('localization.revise.editText')"
                        :aria-invalid="cueTextState(cue) === 'empty' || cueTextState(cue) === 'long'"
                        @input="onCueInput(cue, $event.target.value)"
                        class="w-full rounded-lg border bg-zinc-950 px-2 py-1 text-xs text-zinc-100 focus:outline-none"
                        :class="textErrorText(cueTextState(cue)) ? 'border-red-500/60' : 'border-zinc-700 focus:border-indigo-500'"
                      />
                      <div class="flex justify-between text-[10px]">
                        <span class="text-red-300">{{ textErrorText(cueTextState(cue)) }}</span>
                        <span class="font-mono text-zinc-500">{{ currentCueText(cue).trim().length }} / {{ REVISE_TEXT_MAX }}</span>
                      </div>
                    </template>
                  </div>
                </template>
                <template v-else>{{ cue.translated_text }}</template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>

    <!-- 6. MATCH VOICE STAGE -->
    <template v-else-if="stage === 'match_voice' && detail?.available">
      <div class="flex flex-wrap items-center justify-between gap-2 text-xs text-zinc-400">
        <span>{{ t('localization.inspector.model') }}: <code class="font-mono text-zinc-300">{{ stageData.model || '—' }}</code></span>
        <span v-if="stageData.speaker_detection?.method">
          {{ t(`localization.speakerMethods.${stageData.speaker_detection.method}`) }}
        </span>
      </div>
      <p v-if="stageData.voice_revision_error" class="text-[11px] text-amber-300">
        {{ t('localization.revise.voiceUnavailable', { reason: stageData.voice_revision_error }) }}
      </p>
      <div class="grid gap-3 md:grid-cols-2">
        <div
          v-for="(sp, idx) in (stageData.speakers || [])"
          :key="sp.id || idx"
          class="rounded-xl border border-zinc-800 bg-zinc-950/60 p-3.5 space-y-2.5"
        >
          <div class="flex items-start justify-between gap-2">
            <div>
              <div class="text-xs font-semibold text-zinc-100">
                {{ sp.role_label || sp.id }}
                <span v-if="sp.gender" class="ml-1 font-normal text-zinc-400">
                  ({{ genderText(sp.gender) }}{{ sp.approximate_age ? ` · ${sp.approximate_age}` : '' }})
                </span>
              </div>
              <div class="mt-1 flex flex-wrap items-center gap-1.5 text-xs">
                <span class="rounded bg-indigo-500/15 px-2 py-0.5 font-medium text-indigo-300">
                  → {{ sp.voice_name || sp.voice_id }}
                </span>
                <span class="rounded-full px-2 py-0.5 text-[10px]"
                  :class="sp.voice_native ? 'bg-emerald-500/15 text-emerald-300' : 'bg-amber-500/15 text-amber-300'">
                  {{ sp.voice_native ? t('localization.inspector.nativeVoice') : t('localization.inspector.multilingualVoice') }}
                </span>
                <span v-if="sp.voice_gender" class="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-zinc-400">
                  {{ genderText(sp.voice_gender) }}
                </span>
              </div>
            </div>
            <span class="font-mono text-[11px] text-zinc-500">{{ t('localization.cueTotal', { count: sp.cue_count || 0 }) }}</span>
          </div>
          <p v-if="sp.match_reason" class="text-xs leading-relaxed text-zinc-300">
            <span class="text-zinc-500">{{ t('localization.inspector.matchReason') }}：</span>{{ sp.match_reason }}
          </p>
          <div v-if="sp.sample_audio_url">
            <audio :ref="registerAudio" controls preload="metadata" :src="sp.sample_audio_url" @play="onAudioPlay" class="h-8 w-full" />
          </div>

          <!-- Per-task voice revision (does not touch global settings) -->
          <div class="space-y-1.5 border-t border-zinc-800/80 pt-2 text-[11px]">
            <div class="flex flex-wrap items-center gap-1.5 text-zinc-400">
              <span>{{ t('localization.revise.voiceCurrent') }}：<span class="text-zinc-200">{{ sp.voice_name || sp.name || sp.voice_id }}</span></span>
              <span class="rounded-full px-2 py-0.5 text-[10px]"
                :class="sp.manual_voice ? 'bg-emerald-500/15 text-emerald-300' : 'bg-zinc-800 text-zinc-400'">
                {{ sp.manual_voice ? t('localization.revise.voiceManual') : t('localization.revise.voiceAuto') }}
              </span>
              <span v-if="voiceState(voiceDraft(sp.id)) === 'changed'" class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-300">
                {{ t('localization.compliance.unsavedBadge') }}
              </span>
            </div>
            <template v-if="canEdit && !stageData.voice_revision_error">
              <div v-if="voiceState(voiceDraft(sp.id)) === 'changed'" class="flex flex-wrap items-center gap-2 text-amber-200">
                <span>{{ t('localization.revise.voiceDraft', { name: voiceNameOf(voiceDraft(sp.id).value) }) }}</span>
                <button type="button" @click="clearVoice(sp)" class="rounded border border-zinc-700 px-2 py-0.5 text-zinc-300 hover:border-zinc-500">
                  {{ t('localization.revise.voiceKeep') }}
                </button>
              </div>
              <button type="button" @click="toggleVoicePanel(sp)" :aria-expanded="!!voiceOpen[sp.id]"
                class="rounded border border-zinc-700 px-2 py-0.5 text-zinc-300 hover:border-indigo-500/60">
                {{ t('localization.revise.voiceChange') }}
              </button>
              <div v-if="voiceOpen[sp.id]" class="space-y-1.5 rounded-lg border border-zinc-800 bg-zinc-900/60 p-2">
                <template v-if="(stageData.voice_options || []).length">
                  <input
                    v-model="voiceQuery[sp.id]"
                    type="search"
                    :placeholder="t('localization.revise.voiceSearch')"
                    class="min-h-7 w-full rounded border border-zinc-700 bg-zinc-950 px-2 text-xs text-zinc-200 placeholder-zinc-500 focus:border-indigo-500 focus:outline-none"
                  />
                  <ul class="max-h-44 space-y-1 overflow-y-auto pr-1">
                    <li v-for="opt in voiceOptions(sp)" :key="opt.id" class="rounded border border-zinc-800 px-2 py-1">
                      <div class="flex items-center justify-between gap-2">
                        <div class="min-w-0">
                          <div class="truncate text-zinc-200">{{ opt.name || opt.id }}</div>
                          <div class="truncate font-mono text-[10px] text-zinc-500">{{ opt.id }}</div>
                        </div>
                        <div class="flex shrink-0 items-center gap-1">
                          <button v-if="opt.preview_url" type="button" @click="togglePreview(sp, opt)"
                            class="rounded border border-zinc-700 px-2 py-0.5 text-zinc-300 hover:border-indigo-500/60">
                            {{ t('localization.revise.voicePreview') }}
                          </button>
                          <button type="button" @click="chooseVoice(sp, opt)"
                            :aria-pressed="(voiceDraft(sp.id)?.value || sp.voice_id) === opt.id"
                            class="rounded border px-2 py-0.5"
                            :class="(voiceDraft(sp.id)?.value || sp.voice_id) === opt.id
                              ? 'border-indigo-500 bg-indigo-500/20 text-indigo-300'
                              : 'border-zinc-700 text-zinc-300 hover:border-indigo-500/60'">
                            {{ opt.id === sp.voice_id
                              ? t('localization.revise.voiceCurrent')
                              : (voiceDraft(sp.id)?.value === opt.id ? t('localization.revise.voiceSelected') : t('localization.revise.voiceUse')) }}
                          </button>
                        </div>
                      </div>
                      <audio v-if="previewKey === `${sp.id}:${opt.id}`" :ref="registerAudio" :src="opt.preview_url" controls autoplay
                        @play="onAudioPlay" class="mt-1 h-8 w-full" />
                    </li>
                  </ul>
                </template>
                <p v-else class="text-zinc-500">{{ t('localization.revise.voiceNoOptions') }}</p>
                <p class="text-[10px] text-zinc-500">{{ t('localization.revise.voiceNote') }}</p>
              </div>
            </template>
          </div>
        </div>
      </div>
    </template>

    <!-- 7. SYNTHESIZE STAGE -->
    <template v-else-if="stage === 'synthesize' && detail?.available">
      <div class="grid gap-3 grid-cols-2 lg:grid-cols-4">
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.totalCues') }}</div>
          <div class="mt-1 font-mono text-base font-semibold text-zinc-100">{{ stageData.cue_count ?? 0 }}</div>
        </div>
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.shortenedCues') }}</div>
          <div class="mt-1 font-mono text-base font-semibold text-indigo-300">{{ stageData.shortened_count ?? 0 }}</div>
        </div>
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.tempoCues') }}</div>
          <div class="mt-1 font-mono text-base font-semibold text-emerald-300">{{ stageData.tempo_adjusted_count ?? 0 }}</div>
        </div>
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.fallbackCues') }}</div>
          <div class="mt-1 font-mono text-base font-semibold" :class="(stageData.fallback_count || 0) > 0 ? 'text-amber-300' : 'text-zinc-300'">
            {{ stageData.fallback_count ?? 0 }}
          </div>
        </div>
      </div>

      <div v-if="stageData.cues?.length" tabindex="0" role="region" :aria-label="t('localization.stages.synthesize')"
        class="vh-table-region max-h-80 overflow-y-auto border border-zinc-800 bg-zinc-950/50">
        <table class="vh-table text-left text-xs">
          <thead class="bg-zinc-900 text-zinc-400">
            <tr>
              <th class="px-3 py-2 font-medium w-24">{{ t('localization.inspector.colVoice') }}</th>
              <th class="px-3 py-2 font-medium">{{ t('localization.inspector.colTranslated') }}</th>
              <th class="px-3 py-2 font-medium w-32">{{ t('localization.inspector.colDurationRatio') }}</th>
              <th class="px-3 py-2 font-medium w-28">{{ t('localization.inspector.colStatus') }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-zinc-800/70">
            <tr v-for="row in stageData.cues" :key="row.id" class="hover:bg-zinc-800/40">
              <td class="px-3 py-2 font-mono text-[11px] text-zinc-400">{{ row.speaker || '—' }}</td>
              <td class="px-3 py-2 text-zinc-200">{{ row.text }}</td>
              <td class="px-3 py-2 font-mono text-[11px] text-zinc-400">{{ row.budget_ms }} / {{ row.final_spoken_ms }} ms</td>
              <td class="px-3 py-2 text-[11px]">
                <span v-if="row.fallback" class="rounded bg-amber-500/15 px-1.5 py-0.5 text-amber-300">fallback</span>
                <span v-else-if="row.shortened" class="rounded bg-indigo-500/15 px-1.5 py-0.5 text-indigo-300">shortened</span>
                <span v-if="row.tempo && row.tempo > 1.01" class="ml-1 font-mono text-emerald-300">{{ row.tempo }}×</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>

    <!-- 8. INTERPRET STAGE (OpenAI direct) -->
    <template v-else-if="stage === 'interpret' && detail?.available">
      <p class="text-xs text-zinc-400">{{ t('localization.inspector.directInterpretNote') }}</p>
      <div class="flex flex-wrap gap-3 text-xs text-zinc-300">
        <span>{{ t('localization.inspector.model') }}: <code class="font-mono">{{ stageData.model }}</code> ({{ stageData.protocol }})</span>
        <span>{{ t('localization.inspector.cueCount') }}: <strong class="font-mono">{{ stageData.cue_count }}</strong></span>
        <span>{{ t('localization.inspector.fallbackCues') }}: <strong class="font-mono">{{ stageData.fallback_count }}</strong></span>
      </div>
    </template>

    <!-- 9. MIX STAGE -->
    <template v-else-if="stage === 'mix' && detail?.available">
      <div class="grid gap-3 sm:grid-cols-3">
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.mixClipCount') }}</div>
          <div class="mt-1 font-mono text-sm font-semibold text-zinc-100">{{ stageData.clip_count ?? 0 }}</div>
        </div>
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.fallbackCues') }}</div>
          <div class="mt-1 font-mono text-sm font-semibold text-zinc-200">{{ stageData.fallback_count ?? 0 }}</div>
        </div>
        <div class="rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
          <div class="text-[11px] text-zinc-500">{{ t('localization.inspector.outputSize') }}</div>
          <div class="mt-1 font-mono text-sm font-semibold text-zinc-200">{{ fmtSize(stageData.file_size || 0) }}</div>
        </div>
      </div>
      <div v-if="stageData.fallback_ranges?.length" class="flex flex-wrap gap-2 text-xs">
        <button v-for="range in stageData.fallback_ranges" :key="`${range.start_ms}-${range.end_ms}`"
          type="button" @click="emit('seek', range.start_ms)"
          class="rounded-full bg-amber-500/15 px-2.5 py-0.5 font-mono text-amber-300 hover:underline">
          {{ fmtMs(range.start_ms) }} – {{ fmtMs(range.end_ms) }}
        </button>
      </div>
    </template>

    <!-- 10. EXPORT STAGE -->
    <template v-else-if="stage === 'export' && detail?.available">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="text-xs text-zinc-300">
          {{ t('localization.inspector.cueCount') }}: <strong class="font-mono">{{ stageData.cue_count ?? 0 }}</strong>
          <span v-if="stageData.estimated_subtitle_timing" class="ml-2 text-amber-300">· {{ t('localization.estimated') }}</span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button v-if="selectedTask?.mp4_url" type="button" @click="emit('play-dub', selectedTask)"
            class="rounded-lg bg-indigo-500 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-400">
            ▶ {{ t('localization.inspector.playDubNow') }}
          </button>
          <a v-for="file in (stageData.files || [])" :key="file.name" :href="file.url" download
            class="rounded-lg border border-zinc-700 px-2.5 py-1.5 text-xs text-zinc-300 hover:border-indigo-500/60">
            {{ file.name }} ({{ fmtSize(file.size) }})
          </a>
        </div>
      </div>
    </template>

    <!-- Native Frame Lightbox <dialog> -->
    <dialog
      ref="lightboxDialog"
      class="vh-dialog vh-dialog-lg"
      closedby="any"
      aria-labelledby="vh-frame-lightbox-title"
      @close="handleLightboxClose"
      @cancel.prevent="closeLightbox"
      @pointerup="onLightboxPointerUp"
    >
      <div v-if="lightboxItem" class="overflow-hidden rounded-2xl border border-zinc-700 bg-zinc-900 text-zinc-100 shadow-2xl">
        <div class="flex items-center justify-between border-b border-zinc-800 px-4 py-3 text-xs">
          <span id="vh-frame-lightbox-title" class="font-medium">
            {{ lightboxItem.speakerLabel }}
            <span v-if="lightboxItem.tsMs != null" class="ml-2 font-mono text-indigo-300">{{ fmtMs(lightboxItem.tsMs) }}</span>
          </span>
          <div class="flex items-center gap-2">
            <button v-if="lightboxItem.tsMs != null" type="button"
              @click="emit('seek', lightboxItem.tsMs); closeLightbox()"
              class="rounded border border-indigo-500/40 bg-indigo-500/15 px-2.5 py-1 text-[11px] text-indigo-300 hover:bg-indigo-500/25">
              {{ t('localization.inspector.colTime') }} ↗
            </button>
            <button type="button" @click="closeLightbox" class="rounded px-2 py-1 text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200">
              ✕
            </button>
          </div>
        </div>
        <img :src="lightboxItem.url" :alt="lightboxItem.speakerLabel" class="max-h-[75dvh] w-full bg-black object-contain" />
      </div>
    </dialog>
  </section>
</template>
