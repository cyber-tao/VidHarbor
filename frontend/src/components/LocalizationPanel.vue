<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { api } from '../api.js'
import { fmtDateTime, languageLabel } from '../format.js'
import { t } from '../i18n.js'

const props = defineProps({
  video: { type: Object, required: true },
  tasks: { type: Array, required: true },
})
const emit = defineEmits(['update-task', 'delete-result'])

const source = ref(null)
const expanded = ref(false)
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const errorEl = ref(null)
const titleEl = ref(null)
const deleteDialog = ref(null)
const deleteTarget = ref(null)
const mode = ref('dub')
const targets = ref([])
const audio = ref('')
const subtitle = ref('')
const originalLanguage = ref('auto')
const llm = ref('openai')
const asr = ref('openai')
const tts = ref('openai')
const chosenInterpret = ref('')
const authorized = ref(false)
const control = 'w-full rounded-lg border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-200'

const modes = ['subtitle', 'dub', 'interpret']
const active = computed(() => props.tasks.some(isActive))
const interpretProvider = computed({
  get: () => chosenInterpret.value || ([llm.value, asr.value, tts.value].every(provider => provider === 'volc') ? 'volc' : 'openai'),
  set: value => { chosenInterpret.value = value },
})
const volcStyle = computed(() => mode.value === 'interpret' && interpretProvider.value === 'volc')
const languageOptions = computed(() => {
  if (!source.value) return []
  const { languages, capabilities } = source.value
  if (mode.value === 'interpret') {
    const input = originalLanguage.value.split('-')[0]
    const supported = volcStyle.value ? capabilities.volc_interpret : capabilities.openai_interpret
    return supported.filter(language => language.split('-')[0] !== input)
  }
  return mode.value === 'dub' && tts.value === 'volc' ? capabilities.volc_tts : languages
})
const needsAuthorization = computed(() =>
  mode.value === 'dub' && tts.value === 'openai' && source.value?.configured.openai_custom_voice,
)
const targetOptions = computed(() => languageOptions.value.map(value => ({ value, label: languageLabel(value) })))
const disclosure = computed(() => {
  if (mode.value === 'interpret') {
    if (volcStyle.value) return t('localization.volcInterpretDisclosure')
    return t('localization.interpretDisclosure', { asr: providerLabel(asr.value) })
  }
  const text = t('localization.translationDisclosure', {
    llm: providerLabel(llm.value), asr: providerLabel(asr.value),
  })
  return mode.value === 'dub' ? text + ' ' + t('localization.dubDisclosure', { tts: providerLabel(tts.value) }) : text
})

watch(languageOptions, values => { targets.value = targets.value.filter(value => values.includes(value)) })
watch([mode, tts], () => { authorized.value = false })

function providerLabel(provider) {
  return t('localization.providers.' + provider)
}

function providerOption(provider) {
  return providerLabel(provider) + (source.value.configured[provider] ? '' : ' · ' + t('localization.unconfigured'))
}

function isActive(task) {
  return ['pending', 'running'].includes(task.status)
}

async function toggleForm() {
  expanded.value = !expanded.value
  if (!expanded.value || source.value) return
  loading.value = true
  error.value = ''
  try {
    const data = await api.localizationSource(props.video.id)
    source.value = data
    llm.value = data.defaults.llm
    asr.value = data.defaults.asr
    tts.value = data.defaults.tts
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
      llm_provider: volcStyle.value ? 'volc' : llm.value,
      asr_provider: volcStyle.value ? 'volc' : asr.value,
      tts_provider: volcStyle.value ? 'volc' : tts.value,
      interpret_provider: mode.value === 'interpret' ? interpretProvider.value : null,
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

function confirmDelete(task) {
  deleteTarget.value = task
  deleteDialog.value.returnValue = ''
  deleteDialog.value.showModal()
}

function onDeleteDialogClose() {
  const task = deleteTarget.value
  const confirmed = deleteDialog.value.returnValue === 'delete'
  deleteTarget.value = null
  if (!task || !confirmed) return
  return act(async () => {
    await api.deleteLocalizationResult(props.video.id, task.id)
    emit('delete-result', task)
    await nextTick()
    titleEl.value?.focus()
  })
}
</script>

<template>
  <section aria-labelledby="localization-title" class="space-y-3 rounded-xl border border-zinc-800 bg-zinc-900/60 p-4">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <h2 id="localization-title" ref="titleEl" tabindex="-1" class="text-sm font-medium text-zinc-200">{{ t('localization.title') }}</h2>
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
            <select v-model="originalLanguage" name="source_language" :class="control">
              <option value="auto">{{ t('localization.automatic') }}</option>
              <option v-for="language in source.languages" :key="language" :value="language">{{ languageLabel(language) }}</option>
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
            </details>
          </fieldset>
        </div>
        <fieldset v-if="mode === 'interpret'" class="space-y-1">
          <legend class="mb-1 text-xs text-zinc-400">{{ t('localization.interpretMethod') }}</legend>
          <label v-for="provider in ['volc', 'openai']" :key="provider"
            class="flex items-center gap-2 py-1 text-sm text-zinc-200">
            <input v-model="interpretProvider" type="radio" name="interpret_provider" :value="provider"
              class="accent-indigo-500" />
            <span>{{ t('localization.interpretProviders.' + provider) }}</span>
          </label>
        </fieldset>
        <div v-if="!volcStyle" class="grid gap-3 sm:grid-cols-3">
          <label v-if="mode !== 'interpret'" class="space-y-1 text-xs text-zinc-400">
            <span>{{ t('localization.llm') }}</span>
            <select v-model="llm" name="llm_provider" :class="control">
              <option v-for="value in ['openai', 'volc']" :key="value" :value="value">{{ providerOption(value) }}</option>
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
        </div>
        <label v-if="needsAuthorization" class="flex items-center gap-2 text-sm text-zinc-200">
          <input v-model="authorized" name="clone_authorized" type="checkbox" required class="accent-indigo-500" />
          <span>{{ t('localization.authorization') }}</span>
        </label>
        <p class="text-xs leading-5 text-zinc-400">{{ disclosure }}</p>
        <p v-if="mode === 'interpret' && !source.configured[interpretProvider]" class="text-xs leading-5 text-zinc-400">
          {{ t(volcStyle ? 'localization.volcRequired' : 'localization.openaiRequired') }}
        </p>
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
            {{ languageLabel(task.language) }} · {{ t(task.mode === 'interpret' && task.interpret_provider === 'volc'
              ? 'localization.volcStyle' : 'localization.modes.' + task.mode) }}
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
          <button v-if="task.status === 'completed'" type="button" :disabled="busy"
            class="text-red-300 hover:underline disabled:opacity-50" @click="confirmDelete(task)">
            {{ t('localization.deleteResult') }}
          </button>
          <button v-if="['failed', 'canceled'].includes(task.status)" type="button" :disabled="busy || active"
            class="text-indigo-300 hover:underline disabled:opacity-50" @click="retry(task)">
            {{ t('localization.retry') }}
          </button>
        </div>
      </li>
    </ul>

    <dialog ref="deleteDialog" aria-labelledby="localization-delete-title" aria-describedby="localization-delete-scope"
      class="fixed inset-0 !m-auto h-fit max-h-[calc(100%-2rem)] w-[calc(100%-2rem)] max-w-sm overflow-auto rounded-xl border border-zinc-700 bg-zinc-900 p-5 text-zinc-200"
      @close="onDeleteDialogClose">
      <h1 id="localization-delete-title" class="text-sm font-semibold">{{ t('localization.deleteTitle') }}</h1>
      <p id="localization-delete-scope" class="mt-2 text-sm leading-6 text-zinc-300">
        {{ deleteTarget && t(deleteTarget.mp4_url ? 'localization.deleteDubScope' : 'localization.deleteSubtitleScope',
          { language: languageLabel(deleteTarget.language) }) }}
      </p>
      <form method="dialog" class="mt-4 flex justify-end gap-2">
        <button type="submit" value="keep" autofocus
          class="rounded-lg border border-zinc-700 px-3 py-2 text-xs hover:bg-zinc-800">
          {{ t('localization.keepResult') }}
        </button>
        <button type="submit" value="delete" class="rounded-lg bg-red-700 px-3 py-2 text-xs text-white hover:bg-red-600">
          {{ t('localization.deleteResult') }}
        </button>
      </form>
    </dialog>
  </section>
</template>

<style scoped>
dialog:modal {
  overscroll-behavior: contain;
}

dialog::backdrop {
  background: rgb(0 0 0 / 65%);
  overflow: hidden;
  overscroll-behavior: contain;
}
</style>
