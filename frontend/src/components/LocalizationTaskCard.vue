<script setup>
import { computed } from 'vue'
import { fmtDateTime, fmtDuration, fmtTime, languageLabel } from '../format.js'
import { t } from '../i18n.js'

const props = defineProps({
  task: { type: Object, required: true },
  now: { type: Number, default: 0 },
  busy: Boolean,
  videoBusy: Boolean,
  canPreview: Boolean,
  live: Boolean,
  cancelPending: Boolean,
})
const emit = defineEmits(['cancel', 'retry', 'delete', 'preview'])

const active = computed(() => ['pending', 'running'].includes(props.task.status))
const completed = computed(() => props.task.status === 'completed')
const currentStage = computed(() => props.task.failed_stage || props.task.stage || props.task.status)
const modeKey = computed(() => props.task.mode === 'interpret' && props.task.interpret_provider === 'volc'
  ? 'localization.volcStyle' : 'localization.modes.' + props.task.mode)
const plan = computed(() => props.task.stage_plan || [])
const steps = computed(() => props.task.steps || {})
const stepHistory = computed(() => Object.keys(steps.value).length > 0)
const stepIndex = computed(() => plan.value.indexOf(currentStage.value))
const progress = computed(() => {
  const value = props.task.progress
  if (typeof value !== 'number' || !Number.isFinite(value) || props.task.status === 'pending') return null
  return Math.round(Math.max(0, Math.min(1, value)) * 100)
})
const speakers = computed(() => props.task.speakers || [])
const detection = computed(() => props.task.speaker_detection)
const phase = computed(() => {
  if (!props.task.progress_detail?.phase) return ''
  const key = 'localization.phases.' + props.task.progress_detail.phase
  const label = t(key)
  return label === key ? '' : label
})

function duration(start, end) {
  const from = start ? new Date(start).getTime() : NaN
  const to = typeof end === 'number' ? end : end ? new Date(end).getTime() : NaN
  if (!Number.isFinite(from) || !Number.isFinite(to) || to < from) return ''
  const seconds = Math.floor((to - from) / 1000)
  return seconds ? fmtDuration(seconds) : '00:00'
}

function mediaTime(ms) {
  const wholeSeconds = Math.floor(ms / 1000)
  const minutes = Math.floor(wholeSeconds / 60)
  return minutes + ':' + String(wholeSeconds % 60).padStart(2, '0') + '.' + String(ms % 1000).padStart(3, '0')
}

const elapsed = computed(() => duration(props.task.started_at || props.task.created_at,
  active.value ? props.now : props.task.finished_at))

function stageLabel(stage) {
  const key = 'localization.stages.' + stage
  const label = t(key)
  return label === key ? stage.replaceAll('_', ' ') : label
}

function stepState(stage, index) {
  const step = steps.value[stage]
  if (currentStage.value === stage && props.task.status === 'failed') return 'failed'
  if (step?.reused) return 'reused'
  if (step?.finished_at) return 'done'
  if (currentStage.value === stage && props.task.status === 'running') return 'current'
  if (stepHistory.value && (completed.value || index < stepIndex.value)) return 'skipped'
  return 'waiting'
}

function counter(detail) {
  if (!Number.isFinite(detail?.current) || !Number.isFinite(detail?.total) || detail.total <= 0) return ''
  const key = 'localization.units.' + detail.unit
  const unit = t(key)
  return t('localization.stepCount', { current: detail.current, total: detail.total, unit: unit === key ? '' : unit }).trim()
}

const stepRows = computed(() => plan.value.map((stage, index) => ({
  stage,
  state: stepState(stage, index),
  count: counter(steps.value[stage]),
  duration: duration(steps.value[stage]?.started_at, steps.value[stage]?.finished_at),
})))
const stateMarks = { done: '✓', reused: '↻', current: '●', failed: '!', skipped: '–', waiting: '·' }
const stateClasses = {
  done: 'text-emerald-300', reused: 'text-emerald-300', current: 'text-indigo-300',
  failed: 'text-red-400', skipped: 'text-zinc-500', waiting: 'text-zinc-500',
}
</script>

<template>
  <article class="min-w-0 rounded-xl border p-3.5 sm:p-4"
    :class="active ? 'border-indigo-500/40 bg-zinc-950/50' : 'border-zinc-800 bg-zinc-950/40'">
    <header class="flex min-w-0 flex-wrap items-start justify-between gap-x-4 gap-y-2">
      <div class="min-w-0">
        <h4 class="break-words text-sm font-semibold text-zinc-100">{{ languageLabel(task.language) }}</h4>
        <p class="mt-0.5 break-words text-xs text-zinc-400">{{ t(modeKey) }}</p>
      </div>
      <p class="text-xs font-medium" :class="{
        'text-indigo-300': active, 'text-emerald-300': completed, 'text-red-400': task.status === 'failed',
        'text-zinc-400': task.status === 'canceled',
      }">{{ stageLabel(task.status) }}</p>
    </header>

    <div v-if="active" class="mt-3.5 space-y-2">
      <div class="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <p v-if="task.status === 'running'" class="text-sm font-medium text-zinc-200" role="status">{{ stageLabel(currentStage) }}</p>
        <span v-if="progress !== null" class="font-mono text-sm font-medium text-zinc-200">{{ progress }}%</span>
      </div>
      <progress v-if="progress !== null" :value="progress" max="100"
        :aria-label="t('localization.totalProgress')"
        class="task-progress block h-2 w-full" />
      <p v-if="phase" class="text-xs text-zinc-300" role="status">{{ phase }}</p>
      <p v-if="counter(task.progress_detail)" class="text-xs font-medium text-zinc-300">
        {{ counter(task.progress_detail) }}
      </p>
      <p v-else-if="task.status === 'pending'" class="text-xs text-zinc-400">{{ t('localization.queueHint') }}</p>
      <div class="flex flex-wrap gap-x-4 gap-y-1 text-xs text-zinc-400">
        <span v-if="elapsed">{{ t(task.status === 'pending' ? 'localization.queuedFor' : 'localization.elapsed', { time: elapsed }) }}</span>
        <time v-if="task.updated_at" :datetime="task.updated_at" :title="fmtDateTime(task.updated_at)">
          {{ t('localization.lastUpdate', { time: fmtTime(Date.parse(task.updated_at) / 1000) }) }}
        </time>
      </div>
      <p v-if="!live" class="text-xs text-zinc-400">{{ t('localization.pollingStatus') }}</p>
    </div>
    <div v-else-if="task.error || task.status === 'failed'" class="mt-3 rounded-lg border border-red-500/30 px-3 py-2.5">
      <p class="text-xs font-medium text-red-300">
        {{ task.failed_stage ? t('localization.failedAt', { stage: stageLabel(task.failed_stage) }) : t('localization.stages.failed') }}
      </p>
      <p v-if="task.error" class="mt-1 break-words text-xs leading-5 text-zinc-300">{{ task.error }}</p>
    </div>

    <details v-if="stepRows.length && (active || stepHistory)" :open="task.status === 'running'"
      class="mt-3 rounded-lg border border-zinc-800 px-3">
      <summary class="min-h-11 cursor-pointer py-3 text-xs font-medium text-zinc-300">
        {{ t('localization.processingDetails') }}
      </summary>
      <ol class="space-y-2 border-t border-zinc-800 py-3 text-xs">
        <li v-for="row in stepRows" :key="row.stage" :aria-current="row.state === 'current' ? 'step' : undefined"
          class="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
          <span class="flex min-w-0 items-baseline gap-2" :class="row.state === 'current' ? 'font-medium text-zinc-100' : 'text-zinc-300'">
            <span aria-hidden="true" class="w-3 shrink-0 text-center" :class="stateClasses[row.state]">{{ stateMarks[row.state] }}</span>
            <span>{{ stageLabel(row.stage) }}</span>
          </span>
          <span class="flex flex-wrap items-baseline gap-x-2 text-zinc-400">
            <span>{{ t('localization.stepStates.' + row.state) }}</span>
            <span v-if="row.count">{{ row.count }}</span>
            <span v-if="row.duration" class="font-mono">{{ row.duration }}</span>
          </span>
        </li>
      </ol>
    </details>

    <details v-if="speakers.length || detection" :open="active && speakers.length > 0" class="mt-3 rounded-lg border border-zinc-800 px-3">
      <summary class="min-h-11 cursor-pointer py-3 text-xs font-medium text-zinc-300">
        {{ t('localization.speakerVoices') }}
        <span v-if="Number.isFinite(detection?.detected)" class="ml-1 text-zinc-400">{{ t('localization.speakerTotal', { count: detection.detected }) }}</span>
      </summary>
      <div class="space-y-2 border-t border-zinc-800 py-3 text-xs">
        <p v-if="detection" class="text-zinc-400">{{ t('localization.speakerMethods.' + detection.method) }}</p>
        <p v-if="detection?.unassigned_cues" class="text-zinc-400">{{ t('localization.unassignedCues', { count: detection.unassigned_cues }) }}</p>
        <dl v-if="speakers.length" class="space-y-2">
          <div v-for="(speaker, index) in speakers" :key="speaker.id" class="grid min-w-0 gap-1 sm:grid-cols-[auto_minmax(0,1fr)] sm:gap-3">
            <dt class="text-zinc-400">{{ t('localization.speakerLabel', { index: index + 1 }) }}</dt>
            <dd class="min-w-0 break-words text-zinc-200">
              <span>{{ speaker.voice_name || speaker.voice_id || t('localization.voicePending') }}</span>
              <span v-if="Number.isFinite(speaker.cue_count)" class="ml-2 text-zinc-400">{{ t('localization.cueTotal', { count: speaker.cue_count }) }}</span>
            </dd>
          </div>
        </dl>
      </div>
    </details>

    <details v-if="completed && task.fallback_ranges?.length" class="mt-3 rounded-lg border border-zinc-800 px-3">
      <summary class="min-h-11 cursor-pointer py-3 text-xs font-medium text-zinc-300">
        {{ t('localization.originalDialogueRanges', { count: task.fallback_ranges.length }) }}
      </summary>
      <ul class="flex flex-wrap gap-x-4 gap-y-1 border-t border-zinc-800 py-3 font-mono text-xs text-zinc-300">
        <li v-for="range in task.fallback_ranges" :key="range.start_ms + '-' + range.end_ms">
          {{ mediaTime(range.start_ms) }} – {{ mediaTime(range.end_ms) }}
        </li>
      </ul>
    </details>

    <div v-if="!active" class="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-zinc-500">
      <time v-if="task.finished_at || task.created_at" :datetime="task.finished_at || task.created_at">{{ fmtDateTime(task.finished_at || task.created_at) }}</time>
      <span v-if="elapsed">{{ t('localization.elapsed', { time: elapsed }) }}</span>
      <span v-if="task.estimated_subtitle_timing">{{ t('localization.estimated') }}</span>
    </div>
    <footer class="mt-3 flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 border-t border-zinc-800 pt-2 text-xs">
      <template v-if="completed">
        <button v-if="canPreview && (task.mp4_url || task.vtt_url)" type="button"
          class="min-h-11 rounded-lg border border-indigo-500/50 px-3 font-medium text-indigo-300 hover:bg-indigo-500/10"
          @click="emit('preview', task)">{{ t(task.mp4_url ? 'localization.previewDub' : 'localization.previewSubtitle') }}</button>
        <a v-if="task.mp4_url" :href="task.mp4_url + '?download=true'" :aria-label="t('localization.downloadFile', { format: 'MP4' })"
          class="inline-flex min-h-11 items-center text-indigo-300 hover:underline">MP4</a>
        <a v-if="task.srt_url" :href="task.srt_url + '?download=true'" :aria-label="t('localization.downloadFile', { format: 'SRT' })"
          class="inline-flex min-h-11 items-center text-indigo-300 hover:underline">SRT</a>
        <a v-if="task.vtt_url" :href="task.vtt_url + '?download=true'" :aria-label="t('localization.downloadFile', { format: 'VTT' })"
          class="inline-flex min-h-11 items-center text-indigo-300 hover:underline">VTT</a>
        <a v-if="task.source_srt_url" :href="task.source_srt_url + '?download=true'"
          class="inline-flex min-h-11 items-center text-indigo-300 hover:underline">{{ t('localization.originalSrt') }}</a>
        <button type="button" :disabled="busy" class="min-h-11 text-red-300 hover:underline disabled:opacity-50"
          @click="emit('delete', task)">{{ t('localization.deleteResult') }}</button>
      </template>
      <button v-else-if="active" type="button" :disabled="busy || cancelPending"
        class="min-h-11 rounded-lg border border-zinc-700 px-3 text-zinc-300 hover:bg-zinc-800 disabled:opacity-50"
        @click="emit('cancel', task)">{{ t(cancelPending ? 'localization.cancelPending' : 'localization.cancel') }}</button>
      <button v-else-if="['failed', 'canceled'].includes(task.status)" type="button" :disabled="busy || videoBusy"
        class="min-h-11 rounded-lg border border-indigo-500/50 px-3 font-medium text-indigo-300 hover:bg-indigo-500/10 disabled:opacity-50"
        @click="emit('retry', task)">{{ t('localization.retry') }}</button>
    </footer>
  </article>
</template>

<style scoped>
.task-progress {
  appearance: none;
  overflow: hidden;
  border: 0;
  border-radius: 999px;
  background: rgb(99 102 241 / 18%);
}

.task-progress::-webkit-progress-bar {
  background: transparent;
}

.task-progress::-webkit-progress-value {
  border-radius: 999px;
  background: #6366f1;
}

.task-progress::-moz-progress-bar {
  border-radius: 999px;
  background: #6366f1;
}
</style>
