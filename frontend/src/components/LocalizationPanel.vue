<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { api } from '../api.js'
import { fmtDateTime, languageLabel } from '../format.js'
import { t } from '../i18n.js'

const props = defineProps({
  video: { type: Object, required: true },
  tasks: { type: Array, required: true },
})
const emit = defineEmits(['update-task'])

const source = ref(null)
const expanded = ref(false)
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const errorEl = ref(null)
const mode = ref('dub')
const targets = ref([])
const audio = ref('')
const subtitle = ref('')
const originalLanguage = ref('auto')
const llm = ref('openai')
const asr = ref('openai')
const tts = ref('openai')
const interpret = ref('openai')
const authorized = ref(false)
const control = 'w-full rounded-lg border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-200'

const modes = ['subtitle', 'dub', 'interpret']
const active = computed(() => props.tasks.some(isActive))
const requiresSourceLanguage = computed(() => mode.value === 'interpret' && interpret.value === 'volc')
const languageOptions = computed(() => {
  if (!source.value) return []
  const { languages, capabilities } = source.value
  if (mode.value === 'interpret') {
    const input = originalLanguage.value.split('-')[0]
    if (interpret.value === 'openai') return capabilities.openai_interpret.filter(language => language !== input)
    if (!input || input === 'auto') return []
    return capabilities.volc_ast_targets.filter(language =>
      language !== input && (['zh', 'en'].includes(input) || ['zh', 'en'].includes(language)))
  }
  return mode.value === 'dub' && tts.value === 'volc' ? capabilities.volc_tts : languages
})
const inputLanguages = computed(() => {
  if (!source.value) return []
  const values = requiresSourceLanguage.value
    ? source.value.capabilities.volc_ast_sources : source.value.languages
  return [...new Set(values)]
})
const needsAuthorization = computed(() =>
  (mode.value === 'interpret' && interpret.value === 'volc')
  || (mode.value === 'dub' && tts.value === 'openai' && source.value?.configured.openai_custom_voice),
)
const targetOptions = computed(() => languageOptions.value.map(value => ({ value, label: languageLabel(value) })))
const disclosure = computed(() => {
  if (mode.value === 'interpret') {
    return t('localization.interpretDisclosure', { provider: providerLabel(interpret.value === 'volc' ? 'ast' : 'openai'),
      asr: providerLabel(asr.value) })
  }
  const text = t('localization.translationDisclosure', { llm: providerLabel(llm.value), asr: providerLabel(asr.value) })
  return mode.value === 'dub' ? text + ' ' + t('localization.dubDisclosure', { tts: providerLabel(tts.value) }) : text
})

watch(languageOptions, values => { targets.value = targets.value.filter(value => values.includes(value)) })
watch([mode, interpret, tts], () => { authorized.value = false })
watch(requiresSourceLanguage, required => {
  if (required && !inputLanguages.value.includes(originalLanguage.value)) {
    const track = source.value?.audio_tracks.find(item => item.index === audio.value || (audio.value === '' && item.default))
    const tag = track?.lang?.toLowerCase()
    const detected = inputLanguages.value.find(value => value.toLowerCase() === tag)
    originalLanguage.value = detected || ''
  } else if (!required && !inputLanguages.value.includes(originalLanguage.value)) {
    originalLanguage.value = inputLanguages.value.includes(originalLanguage.value.split('-')[0])
      ? originalLanguage.value.split('-')[0] : 'auto'
  }
})

function providerLabel(provider) {
  return t('localization.providers.' + provider)
}

function providerOption(provider) {
  const key = provider === 'ast' ? 'volc_ast' : provider
  return providerLabel(provider) + (source.value.configured[key] ? '' : ' · ' + t('localization.unconfigured'))
}

function isActive(task) {
  return ['pending', 'running'].includes(task.status)
}

function defaultProvider(preferred, alternatives, configured) {
  return configured[preferred] ? preferred : alternatives.find(provider => configured[provider]) || preferred
}

async function toggleForm() {
  expanded.value = !expanded.value
  if (!expanded.value || source.value) return
  loading.value = true
  error.value = ''
  try {
    const data = await api.localizationSource(props.video.id)
    source.value = data
    const { defaults, configured } = data
    llm.value = defaultProvider(defaults.llm, ['openai', 'ark'], configured)
    asr.value = defaultProvider(defaults.asr, ['openai', 'volc'], configured)
    tts.value = defaultProvider(defaults.tts, ['openai', 'volc'], configured)
    interpret.value = configured.openai || !configured.volc_ast ? 'openai' : 'volc'
    if (!data.audio_tracks.length) mode.value = 'subtitle'
  } catch (e) {
    await showError(e.message)
  } finally {
    loading.value = false
  }
}

async function showError(message) {
  error.value = message
  await nextTick()
  errorEl.value?.focus()
}

async function submit() {
  if (!targets.value.length) {
    await showError(t('localization.pickTarget'))
    return
  }
  const [subtitleKind, subtitleId] = subtitle.value.split(':')
  await act(async () => {
    const result = await api.createLocalization(props.video.id, {
      mode: mode.value,
      target_languages: targets.value,
      source_language: originalLanguage.value.toLowerCase(),
      audio_stream: audio.value === '' ? null : Number(audio.value),
      subtitle_id: subtitleKind === 'file' ? Number(subtitleId) : null,
      subtitle_stream: subtitleKind === 'stream' ? Number(subtitleId) : null,
      llm_provider: llm.value,
      asr_provider: asr.value,
      tts_provider: tts.value,
      interpret_provider: interpret.value,
      clone_authorized: authorized.value,
    })
    for (const task of result.tasks) emit('update-task', task)
    expanded.value = false
  })
}

async function act(action) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await action()
  } catch (e) {
    await showError(e.message)
  } finally {
    busy.value = false
  }
}

function cancel(task) {
  return act(() => api.cancelLocalization(props.video.id, task.id))
}

function retry(task) {
  return act(async () => {
    const result = await api.retryLocalization(props.video.id, task.id)
    emit('update-task', result.task)
  })
}
</script>

<template>
  <section aria-labelledby="localization-title" class="space-y-3 rounded-xl border border-zinc-800 bg-zinc-900/60 p-4">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <h2 id="localization-title" class="text-sm font-medium text-zinc-200">{{ t('localization.title') }}</h2>
      <button v-if="video.file_exists" type="button" :aria-expanded="expanded" aria-controls="localization-form"
        class="rounded-lg border border-indigo-500/50 px-3 py-2 text-xs text-indigo-300 hover:bg-indigo-500/15"
        @click="toggleForm">
        {{ t(expanded ? 'localization.closeForm' : 'localization.newTask') }}
      </button>
    </div>

    <p v-if="error" ref="errorEl" role="alert" tabindex="-1" class="text-xs text-red-400">{{ error }}</p>
    <div id="localization-form" v-show="expanded">
      <p v-if="loading" class="text-xs text-zinc-500">{{ t('videoDetail.loading') }}</p>
      <form v-else-if="source" method="post" :action="'/api/videos/' + video.id + '/localizations'"
        aria-labelledby="localization-title" class="space-y-4" @submit.prevent="submit">
        <fieldset class="space-y-1">
          <legend class="mb-1 text-xs text-zinc-400">{{ t('localization.output') }}</legend>
          <div v-for="option in modes" :key="option" class="flex items-center gap-2">
            <input :id="'localization-' + option" v-model="mode" type="radio" name="mode" :value="option"
              :disabled="option !== 'subtitle' && !source.audio_tracks.length" class="accent-indigo-500" />
            <label :for="'localization-' + option" class="py-1 text-sm text-zinc-200">{{ t('localization.modes.' + option) }}</label>
          </div>
        </fieldset>
        <div class="grid gap-3 sm:grid-cols-2">
          <label v-if="source.audio_tracks.length" class="space-y-1 text-xs text-zinc-400">
            <span>{{ t('localization.audioSource') }}</span>
            <select v-model="audio" name="audio_stream" :class="control">
              <option value="">{{ t('localization.automatic') }}</option>
              <option v-for="track in source.audio_tracks" :key="track.index" :value="track.index">
                {{ track.label || languageLabel(track.lang) }} · {{ track.index }}
              </option>
            </select>
          </label>
          <label class="space-y-1 text-xs text-zinc-400">
            <span>{{ t('localization.originalLanguage') }}</span>
            <select v-model="originalLanguage" name="source_language" :required="requiresSourceLanguage" :class="control">
              <option v-if="requiresSourceLanguage" value="" disabled>{{ t('localization.pickSourceLanguage') }}</option>
              <option v-else value="auto">{{ t('localization.automatic') }}</option>
              <option v-for="language in inputLanguages" :key="language" :value="language">{{ languageLabel(language) }}</option>
            </select>
          </label>
          <label class="space-y-1 text-xs text-zinc-400">
            <span>{{ t('localization.subtitleSource') }}</span>
            <select v-model="subtitle" name="subtitle" :class="control">
              <option value="">{{ t('localization.automatic') }}</option>
              <option v-for="track in video.subtitles" :key="'file:' + track.id" :value="'file:' + track.id">
                {{ languageLabel(track.lang) }}{{ track.auto_generated ? t('videoDetail.autoTag') : '' }}
              </option>
              <option v-for="track in source.subtitle_streams" :key="'stream:' + track.index" :value="'stream:' + track.index">
                {{ languageLabel(track.lang) }} · {{ t('localization.embedded') }}
              </option>
            </select>
          </label>
          <fieldset class="min-w-0 space-y-1 text-xs text-zinc-400">
            <legend>{{ t('localization.targets') }}</legend>
            <details class="rounded-lg border border-zinc-700 bg-zinc-950 text-sm text-zinc-200">
              <summary class="cursor-pointer px-3 py-2">
                {{ targets.length ? targets.map(languageLabel).join('、') : t('localization.pickTarget') }}
              </summary>
              <div v-if="targetOptions.length" class="grid max-h-48 grid-cols-2 gap-x-2 overflow-y-auto border-t border-zinc-800 p-2">
                <label v-for="{ value, label } in targetOptions" :key="value" class="flex min-w-0 items-center gap-2 py-1">
                  <input v-model="targets" type="checkbox" name="target_languages" :value="value" class="accent-indigo-500" />
                  <span>{{ label }}</span>
                </label>
              </div>
              <p v-else class="px-3 py-2 text-xs text-zinc-400">{{ t('localization.pickSourceLanguage') }}</p>
            </details>
          </fieldset>
        </div>
        <div class="grid gap-3 sm:grid-cols-3">
          <label v-if="mode !== 'interpret'" class="space-y-1 text-xs text-zinc-400">
            <span>{{ t('localization.llm') }}</span>
            <select v-model="llm" name="llm_provider" :class="control">
              <option v-for="value in ['openai', 'ark']" :key="value" :value="value">{{ providerOption(value) }}</option>
            </select>
          </label>
          <label class="space-y-1 text-xs text-zinc-400">
            <span>{{ t('localization.asr') }}</span>
            <select v-model="asr" name="asr_provider" :class="control">
              <option v-for="value in ['openai', 'volc']" :key="value" :value="value">{{ providerOption(value) }}</option>
            </select>
          </label>
          <label v-if="mode === 'dub'" class="space-y-1 text-xs text-zinc-400">
            <span>{{ t('localization.tts') }}</span>
            <select v-model="tts" name="tts_provider" :class="control">
              <option v-for="value in ['openai', 'volc']" :key="value" :value="value">{{ providerOption(value) }}</option>
            </select>
          </label>
          <label v-if="mode === 'interpret'" class="space-y-1 text-xs text-zinc-400">
            <span>{{ t('localization.interpret') }}</span>
            <select v-model="interpret" name="interpret_provider" :class="control">
              <option value="openai">{{ providerOption('openai') }}</option>
              <option value="volc">{{ providerOption('ast') }}</option>
            </select>
          </label>
        </div>
        <label v-if="needsAuthorization" class="flex items-center gap-2 text-sm text-zinc-200">
          <input v-model="authorized" name="clone_authorized" type="checkbox" required class="accent-indigo-500" />
          <span>{{ t('localization.authorization') }}</span>
        </label>
        <p class="text-xs leading-5 text-zinc-400">{{ disclosure }}</p>
        <div class="flex flex-wrap items-center gap-3">
          <button type="submit" :disabled="busy || active"
            class="rounded-lg bg-indigo-600 px-4 py-2 text-sm text-white hover:bg-indigo-500 disabled:opacity-50">
            {{ t('localization.start') }}
          </button>
          <span v-if="active" class="text-xs text-zinc-500">{{ t('localization.activeTask') }}</span>
          <RouterLink to="/settings" class="text-xs text-indigo-300 hover:underline">{{ t('localization.providerSettings') }}</RouterLink>
        </div>
      </form>
    </div>

    <ul v-if="tasks.length" class="divide-y divide-zinc-800">
      <li v-for="task in tasks" :key="task.id" class="space-y-2 py-3 text-xs last:pb-0">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="font-medium text-zinc-200">
            {{ languageLabel(task.language) }} · {{ t('localization.modes.' + task.mode) }}
          </span>
          <time class="text-zinc-500" :datetime="task.created_at">{{ fmtDateTime(task.created_at) }}</time>
        </div>
        <p v-if="task.error" class="text-red-400">{{ task.error }}</p>
        <p v-if="task.estimated_subtitle_timing" class="text-zinc-400">{{ t('localization.estimated') }}</p>
        <div v-if="isActive(task)" class="flex flex-wrap items-center gap-3 text-zinc-400">
          <span>{{ t('localization.stages.' + task.stage) }}</span>
          <progress :value="task.progress" max="1" :aria-label="t('localization.stages.' + task.stage)"
            class="h-2 w-24 accent-indigo-500" />
          <button type="button" :disabled="busy" @click="cancel(task)" class="text-indigo-300 hover:underline">
            {{ t('localization.cancel') }}
          </button>
        </div>
        <div v-else class="flex flex-wrap items-center gap-3 text-zinc-500">
          <span>{{ t('localization.stages.' + task.status) }}</span>
          <a v-if="task.srt_url" :href="task.srt_url + '?download=true'" class="text-indigo-300 hover:underline">SRT</a>
          <a v-if="task.vtt_url" :href="task.vtt_url + '?download=true'" class="text-indigo-300 hover:underline">VTT</a>
          <a v-if="task.source_srt_url" :href="task.source_srt_url + '?download=true'" class="text-indigo-300 hover:underline">{{ t('localization.originalSrt') }}</a>
          <a v-if="task.mp4_url" :href="task.mp4_url + '?download=true'" class="text-indigo-300 hover:underline">MP4</a>
          <button v-if="['failed', 'canceled'].includes(task.status)" type="button" :disabled="busy || active"
            class="text-indigo-300 hover:underline disabled:opacity-50" @click="retry(task)">
            {{ t('localization.retry') }}
          </button>
        </div>
      </li>
    </ul>
  </section>
</template>
