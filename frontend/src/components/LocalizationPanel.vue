<script setup>
import { computed, nextTick, onUnmounted, ref, watch } from 'vue'
import { api } from '../api.js'
import { languageLabel } from '../format.js'
import { t } from '../i18n.js'
import LocalizationTaskCard from './LocalizationTaskCard.vue'

const props = defineProps({
  video: { type: Object, required: true },
  tasks: { type: Array, required: true },
  live: Boolean,
})
const emit = defineEmits(['update-task', 'delete-result', 'preview-result'])

const source = ref(null)
const expanded = ref(false)
const loading = ref(false)
const busy = ref(false)
const cancelRequested = ref(new Set())
const error = ref('')
const errorEl = ref(null)
const titleEl = ref(null)
const setupEl = ref(null)
const activityEl = ref(null)
const deleteDialog = ref(null)
const deleteTarget = ref(null)
const mode = ref('dub')
const targets = ref([])
const targetQuery = ref('')
const removedTargets = ref([])
const audio = ref('')
const subtitle = ref('')
const originalLanguage = ref('auto')
const llm = ref('openai')
const asr = ref('openai')
const tts = ref('openai')
const chosenInterpret = ref('')
const authorized = ref(false)
const now = ref(Date.now())
let clock
const control = 'min-h-11 w-full min-w-0 rounded-lg border border-zinc-700 bg-zinc-950 px-3 py-2 text-base text-zinc-200 sm:text-sm'

const modes = ['subtitle', 'dub', 'interpret']
const activeTasks = computed(() => props.tasks.filter(isActive))
const history = computed(() => props.tasks.filter(task => !isActive(task)))
const active = computed(() => activeTasks.value.length > 0)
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
const filteredTargets = computed(() => {
  const query = targetQuery.value.trim().toLowerCase()
  if (!query) return targetOptions.value
  return targetOptions.value.filter(({ value, label }) => value.toLowerCase().includes(query) || label.toLowerCase().includes(query))
})
const routeProviders = computed(() => {
  if (volcStyle.value) return [{ service: 'interpretMethod', provider: 'volc' }]
  if (mode.value === 'interpret') return [{ service: 'interpretMethod', provider: 'openai' }, { service: 'asr', provider: asr.value }]
  const route = [{ service: 'llm', provider: llm.value }, { service: 'asr', provider: asr.value }]
  if (mode.value === 'dub') route.push({ service: 'tts', provider: tts.value })
  return route
})
const needsService = computed(() => mode.value === 'interpret' && !source.value?.configured[interpretProvider.value])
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

watch(languageOptions, values => {
  const removed = targets.value.filter(value => !values.includes(value))
  if (removed.length) {
    removedTargets.value = removed
    targets.value = targets.value.filter(value => values.includes(value))
  }
})
watch([mode, tts], () => { authorized.value = false })
watch(activeTasks, tasks => {
  for (const id of cancelRequested.value) {
    if (!tasks.some(task => task.id === id)) cancelRequested.value.delete(id)
  }
})
watch(active, running => {
  window.clearInterval(clock)
  if (running) {
    now.value = Date.now()
    clock = window.setInterval(() => { now.value = Date.now() }, 1000)
  }
}, { immediate: true })
onUnmounted(() => window.clearInterval(clock))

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
  if (expanded.value) await prepareForm()
}

async function prepareForm() {
  if (source.value) {
    await nextTick()
    if (expanded.value) setupEl.value?.focus()
    return
  }
  if (loading.value) return
  loading.value = true
  removedTargets.value = []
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
  await nextTick()
  if (expanded.value) setupEl.value?.focus()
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
  if (needsService.value) {
    await showError(t(volcStyle.value ? 'localization.volcRequired' : 'localization.openaiRequired'))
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
    await nextTick()
    activityEl.value?.focus()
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
  return act(async () => {
    cancelRequested.value.add(task.id)
    try {
      await api.cancelLocalization(props.video.id, task.id)
    } catch (error) {
      cancelRequested.value.delete(task.id)
      throw error
    }
  })
}

function retry(task) {
  return act(async () => {
    const result = await api.retryLocalization(props.video.id, task.id)
    emit('update-task', result.task)
    await nextTick()
    activityEl.value?.focus()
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
  <section aria-labelledby="localization-title" class="min-w-0 rounded-2xl border border-zinc-800 bg-zinc-900/60 p-4 sm:p-5">
    <header class="flex min-w-0 flex-wrap items-center justify-between gap-3">
      <h2 id="localization-title" ref="titleEl" tabindex="-1" class="text-base font-semibold text-zinc-100">
        {{ t('localization.title') }}
      </h2>
      <button v-if="video.file_exists" type="button" :aria-expanded="expanded" aria-controls="localization-form"
        class="min-h-11 rounded-lg px-3.5 text-sm font-medium"
        :class="expanded ? 'border border-zinc-700 text-zinc-300 hover:bg-zinc-800' : 'bg-indigo-600 text-white hover:bg-indigo-500'"
        @click="toggleForm">{{ t(expanded ? 'localization.closeForm' : 'localization.newTask') }}</button>
    </header>

    <p v-if="error" ref="errorEl" role="alert" tabindex="-1"
      class="mt-4 break-words rounded-lg border border-red-500/30 px-3 py-2.5 text-sm text-red-400">{{ error }}</p>

    <section v-if="activeTasks.length" aria-labelledby="localization-activity" class="mt-5 space-y-3">
      <h3 id="localization-activity" ref="activityEl" tabindex="-1" class="text-sm font-medium text-zinc-300">
        {{ t('localization.activity') }}
      </h3>
      <LocalizationTaskCard v-for="task in activeTasks" :key="task.id" :task="task" :now="now" :busy="busy" :live="live"
        :cancel-pending="cancelRequested.has(task.id)" @cancel="cancel" />
    </section>

    <div id="localization-form" v-show="expanded" class="mt-5 rounded-xl border border-zinc-800 bg-zinc-950/40 p-3.5 sm:p-4">
      <h3 id="localization-setup" ref="setupEl" tabindex="-1" class="text-sm font-semibold text-zinc-100">
        {{ t('localization.taskSetup') }}
      </h3>
      <p v-if="loading" role="status" class="mt-3 text-sm text-zinc-400">{{ t('localization.loadingSource') }}</p>
      <button v-else-if="!source" type="button" class="mt-2 min-h-11 rounded-lg px-3 text-sm text-indigo-300 hover:bg-zinc-800"
        @click="prepareForm">{{ t('localization.retry') }}</button>
      <form v-else method="post" :action="'/api/videos/' + video.id + '/localizations'"
        aria-labelledby="localization-setup" class="mt-4 space-y-5" @submit.prevent="submit">
        <fieldset class="min-w-0">
          <legend class="mb-2.5 text-sm font-medium text-zinc-200">{{ t('localization.output') }}</legend>
          <div class="grid gap-2.5 lg:grid-cols-3">
            <label v-for="option in modes" :key="option" :for="'localization-' + option"
              class="flex min-w-0 cursor-pointer items-start gap-2 rounded-xl border p-3"
              :class="[
                option === mode ? 'border-indigo-500/60 bg-zinc-900' : 'border-zinc-800 hover:border-zinc-600',
                option !== 'subtitle' && !source.audio_tracks.length ? 'cursor-not-allowed opacity-50' : '',
              ]">
              <input :id="'localization-' + option" v-model="mode" type="radio" name="mode" :value="option"
                :disabled="option !== 'subtitle' && !source.audio_tracks.length" class="mt-0.5 accent-indigo-500" />
              <span class="block min-w-0 text-sm font-medium text-zinc-200">
                {{ t('localization.modes.' + option) }}
                <span class="mt-1 block text-xs font-normal leading-5 text-zinc-400">{{ t('localization.modeDescriptions.' + option) }}</span>
              </span>
            </label>
          </div>
          <p v-if="!source.audio_tracks.length" class="mt-2 text-xs text-zinc-400">{{ t('localization.noAudio') }}</p>
        </fieldset>

        <fieldset v-if="mode === 'interpret'" class="min-w-0">
          <legend class="mb-2.5 text-sm font-medium text-zinc-200">{{ t('localization.interpretMethod') }}</legend>
          <div class="grid gap-2 sm:grid-cols-2">
            <label v-for="provider in ['volc', 'openai']" :key="provider" :for="'localization-route-' + provider"
              class="flex min-h-11 cursor-pointer items-center gap-2 rounded-lg border px-2.5 py-1.5 text-xs text-zinc-200"
              :class="provider === interpretProvider ? 'border-indigo-500/60 bg-zinc-900' : 'border-zinc-800 hover:border-zinc-600'">
              <input :id="'localization-route-' + provider" v-model="interpretProvider" type="radio" name="interpret_provider"
                :value="provider" class="accent-indigo-500" />
              <span>{{ t('localization.interpretProviders.' + provider) }}</span>
            </label>
          </div>
        </fieldset>

        <fieldset class="min-w-0">
          <legend class="mb-2.5 text-sm font-medium text-zinc-200">
            {{ t('localization.targets') }} <span class="font-normal text-zinc-400">{{ t('localization.required') }}</span>
          </legend>
          <div class="overflow-hidden rounded-xl border border-zinc-800 bg-zinc-900/60">
            <div class="space-y-2 border-b border-zinc-800 p-2.5">
              <label for="localization-target-search" class="block text-xs text-zinc-300">{{ t('localization.findLanguage') }}</label>
              <input id="localization-target-search" v-model="targetQuery" type="search" name="language_search"
                autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" :class="control"
                @keydown.enter="event => { if (!event.isComposing) event.preventDefault() }" />
              <ul v-if="targets.length" class="flex flex-wrap gap-1.5" :aria-label="t('localization.chosenLanguages')">
                <li v-for="language in targets" :key="language" class="max-w-full">
                  <button type="button" :aria-label="t('localization.removeLanguage', { language: languageLabel(language) })"
                    class="min-h-9 max-w-full rounded-md border border-indigo-500/40 px-2 text-xs text-indigo-300 hover:bg-indigo-500/10"
                    @click="targets = targets.filter(value => value !== language)">
                    {{ languageLabel(language) }} <span aria-hidden="true" class="ml-0.5">×</span>
                  </button>
                </li>
              </ul>
            </div>
            <div v-if="filteredTargets.length" class="grid max-h-44 gap-x-2 overflow-y-auto px-2.5 py-1 sm:grid-cols-2 xl:grid-cols-3">
              <label v-for="{ value, label } in filteredTargets" :key="value" :for="'localization-language-' + value"
                class="flex min-h-11 min-w-0 cursor-pointer items-center gap-2 rounded-md px-1.5 text-xs leading-5 text-zinc-200 hover:bg-zinc-800">
                <input :id="'localization-language-' + value" v-model="targets" type="checkbox" name="target_languages"
                  :value="value" class="shrink-0 accent-indigo-500" @change="removedTargets = []" />
                <span class="break-words">{{ label }}</span>
              </label>
            </div>
            <p v-else class="p-3 text-xs text-zinc-400">{{ t('localization.noMatchingLanguages') }}</p>
          </div>
          <p v-if="removedTargets.length" role="status" class="mt-2 text-xs text-zinc-400">
            {{ t('localization.languagesRemoved', { languages: removedTargets.map(languageLabel).join('、') }) }}
          </p>
        </fieldset>

        <details class="rounded-xl border border-zinc-800 bg-zinc-900/40 px-3">
          <summary class="min-h-11 cursor-pointer py-3 text-sm font-medium text-zinc-300">{{ t('localization.advancedSettings') }}</summary>
          <div class="grid min-w-0 gap-3 border-t border-zinc-800 py-3 sm:grid-cols-2">
            <label v-if="source.audio_tracks.length" class="min-w-0 space-y-1 text-xs text-zinc-300">
              <span>{{ t('localization.audioSource') }}</span>
              <select v-model="audio" name="audio_stream" :class="control">
                <option value="">{{ t('localization.automatic') }}</option>
                <option v-for="track in source.audio_tracks" :key="track.index" :value="track.index">
                  {{ track.label || languageLabel(track.lang) }} · {{ track.index }}
                </option>
              </select>
            </label>
            <label class="min-w-0 space-y-1 text-xs text-zinc-300">
              <span>{{ t('localization.originalLanguage') }}</span>
              <select v-model="originalLanguage" name="source_language" :class="control">
                <option value="auto">{{ t('localization.automatic') }}</option>
                <option v-for="language in source.languages" :key="language" :value="language">{{ languageLabel(language) }}</option>
              </select>
            </label>
            <label class="min-w-0 space-y-1 text-xs text-zinc-300">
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
            <label v-if="!volcStyle && mode !== 'interpret'" class="min-w-0 space-y-1 text-xs text-zinc-300">
              <span>{{ t('localization.llm') }}</span>
              <select v-model="llm" name="llm_provider" :class="control">
                <option v-for="value in ['openai', 'volc']" :key="value" :value="value">{{ providerOption(value) }}</option>
              </select>
            </label>
            <label v-if="!volcStyle" class="min-w-0 space-y-1 text-xs text-zinc-300">
              <span>{{ t('localization.asr') }}</span>
              <select v-model="asr" name="asr_provider" :class="control">
                <option v-for="value in ['openai', 'volc']" :key="value" :value="value">{{ providerOption(value) }}</option>
              </select>
            </label>
            <label v-if="mode === 'dub'" class="min-w-0 space-y-1 text-xs text-zinc-300">
              <span>{{ t('localization.tts') }}</span>
              <select v-model="tts" name="tts_provider" :class="control">
                <option v-for="value in ['openai', 'volc']" :key="value" :value="value">{{ providerOption(value) }}</option>
              </select>
            </label>
          </div>
        </details>

        <div class="rounded-xl border border-zinc-800 bg-zinc-900/40 p-3">
          <h4 class="text-xs font-medium text-zinc-200">{{ t('localization.serviceSummary') }}</h4>
          <dl class="mt-2 flex flex-wrap gap-x-3 gap-y-2 text-xs">
            <div v-for="item in routeProviders" :key="item.service" class="min-w-0 rounded-lg border border-zinc-800 px-2.5 py-1.5">
              <dt class="text-zinc-400">{{ t('localization.' + item.service) }}</dt>
              <dd class="mt-0.5 font-medium text-zinc-200">{{ providerOption(item.provider) }}</dd>
            </div>
          </dl>
          <p class="mt-2.5 text-xs leading-5 text-zinc-400">{{ disclosure }}</p>
        </div>

        <label v-if="needsAuthorization" class="flex min-h-11 items-center gap-2 text-sm text-zinc-200">
          <input v-model="authorized" name="clone_authorized" type="checkbox" required class="accent-indigo-500" />
          <span>{{ t('localization.authorization') }}</span>
        </label>
        <p v-if="needsService" class="text-xs text-red-400">{{ t(volcStyle ? 'localization.volcRequired' : 'localization.openaiRequired') }}</p>
        <div class="flex flex-wrap items-center gap-x-4 gap-y-2">
          <button type="submit" :disabled="busy || active"
            class="min-h-11 rounded-lg bg-indigo-600 px-4 text-sm font-medium text-white hover:bg-indigo-500 disabled:opacity-50">
            {{ t('localization.start') }}
          </button>
          <span v-if="active" class="text-xs text-zinc-400">{{ t('localization.activeTask') }}</span>
          <RouterLink to="/settings" class="inline-flex min-h-11 items-center text-xs text-indigo-300 hover:underline">
            {{ t('localization.providerSettings') }}
          </RouterLink>
        </div>
      </form>
    </div>

    <section v-if="history.length" aria-labelledby="localization-results" class="mt-5 space-y-3">
      <h3 id="localization-results" class="text-sm font-medium text-zinc-300">{{ t('localization.results') }}</h3>
      <LocalizationTaskCard v-for="task in history" :key="task.id" :task="task" :busy="busy" :video-busy="active" :can-preview="video.file_exists"
        @retry="retry" @delete="confirmDelete" @preview="item => emit('preview-result', item)" />
    </section>
    <p v-if="!tasks.length && !expanded" class="mt-3 text-sm text-zinc-400">{{ t('localization.emptyTasks') }}</p>

    <dialog ref="deleteDialog" aria-labelledby="localization-delete-title" aria-describedby="localization-delete-scope"
      class="fixed inset-0 !m-auto h-fit max-h-[calc(100%-2rem)] w-[calc(100%-2rem)] max-w-sm overflow-auto rounded-xl border border-zinc-700 bg-zinc-900 p-5 text-zinc-200"
      @close="onDeleteDialogClose">
      <h3 id="localization-delete-title" class="text-sm font-semibold">{{ t('localization.deleteTitle') }}</h3>
      <p id="localization-delete-scope" class="mt-2 text-sm leading-6 text-zinc-300">
        {{ deleteTarget && t(deleteTarget.mp4_url ? 'localization.deleteDubScope' : 'localization.deleteSubtitleScope',
          { language: languageLabel(deleteTarget.language) }) }}
      </p>
      <form method="dialog" class="mt-4 flex justify-end gap-2">
        <button type="submit" value="keep" autofocus
          class="min-h-11 rounded-lg border border-zinc-700 px-3 text-xs hover:bg-zinc-800">
          {{ t('localization.keepResult') }}
        </button>
        <button type="submit" value="delete" class="min-h-11 rounded-lg bg-red-700 px-3 text-xs text-white hover:bg-red-600">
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
