<script setup>
import { computed, ref, shallowRef, useId, watch } from 'vue'
import { api } from '../api.js'
import { languageLabel } from '../format.js'
import { isZh as zh } from '../i18n.js'

const props = defineProps({ dirty: Boolean })
const emit = defineEmits(['select'])
const id = useId()
const catalog = shallowRef(null)
const loading = ref(false)
const error = ref(false)
const query = ref('')
const language = ref('')
const selection = ref('')
const draftNotice = ref('')

const languages = computed(() => [...new Set(catalog.value?.voices.flatMap(voice => voice.languages) ?? [])]
  .sort((left, right) => languageLabel(left).localeCompare(languageLabel(right))))
const matches = computed(() => {
  const search = query.value.trim().toLowerCase()
  return (catalog.value?.voices ?? []).filter(voice => (!language.value || voice.languages.includes(language.value))
    && (!search || voice.id.toLowerCase().includes(search) || voice.name.toLowerCase().includes(search)))
})
const selected = computed(() => matches.value.find(voice => voice.id === selection.value))
const selectedTags = computed(() => {
  const voice = selected.value
  return voice ? [voice.gender, voice.age, voice.style].filter(Boolean).join(' · ') : ''
})

watch(matches, () => {
  if (!selected.value) selection.value = ''
})

async function loadCatalog() {
  if (catalog.value || loading.value) return
  loading.value = true
  error.value = false
  try {
    catalog.value = await api.volcVoiceCatalog()
  } catch {
    error.value = true
  } finally {
    loading.value = false
  }
}

function applySelection(target = '') {
  if (!selected.value) return
  emit('select', selected.value.id, target)
  draftNotice.value = target
    ? (zh.value ? `已填入${languageLabel(target)}音色。请保存设置。` : `${languageLabel(target)} voice added. Save settings to apply it.`)
    : (zh.value ? '已填入默认音色。请保存设置。' : 'Default voice added. Save settings to apply it.')
}

watch([selection, language], () => { draftNotice.value = '' })
watch(() => props.dirty, dirty => { if (!dirty) draftNotice.value = '' })
</script>

<template>
  <details class="min-w-0 rounded-lg border border-zinc-800 px-3"
    @toggle="event => { if (event.currentTarget.open) loadCatalog() }">
    <summary class="cursor-pointer rounded py-2.5 text-xs font-medium text-indigo-300 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-400">
      {{ zh ? '浏览官方音色' : 'Browse official voices' }}
    </summary>
    <div class="min-w-0 space-y-3 pb-3">
      <p v-if="loading" class="text-xs text-zinc-400">{{ zh ? '正在读取音色目录…' : 'Loading voice catalog…' }}</p>
      <div v-else-if="error" class="flex flex-wrap items-center gap-2">
        <p role="status" class="text-xs text-red-300">{{ zh ? '音色目录读取失败。' : 'Could not load the voice catalog.' }}</p>
        <button type="button" class="min-h-8 rounded px-2 text-xs text-indigo-300 underline" @click="loadCatalog">
          {{ zh ? '重试' : 'Retry' }}
        </button>
      </div>
      <template v-else-if="catalog">
        <search class="grid min-w-0 gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(8rem,12rem)]">
          <div class="min-w-0">
            <label :for="`${id}-query`" class="block text-xs text-zinc-400">{{ zh ? '搜索音色名称或 ID' : 'Search by voice name or ID' }}</label>
            <input :id="`${id}-query`" v-model="query" name="volc_voice_search" type="search" autocomplete="off"
              autocorrect="off" autocapitalize="none" spellcheck="false"
              class="mt-1 min-h-9 w-full min-w-0 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-base text-zinc-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400 sm:text-sm" />
          </div>
          <div class="min-w-0">
            <label :for="`${id}-language`" class="block text-xs text-zinc-400">{{ zh ? '语种筛选' : 'Filter by language' }}</label>
            <select :id="`${id}-language`" v-model="language" name="volc_voice_language"
              class="mt-1 min-h-9 w-full min-w-0 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-base text-zinc-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400 sm:text-sm">
              <option value="">{{ zh ? '全部语种' : 'All languages' }}</option>
              <option v-for="code in languages" :key="code" :value="code">{{ languageLabel(code) }}</option>
            </select>
          </div>
        </search>

        <div v-if="matches.length" class="min-w-0">
          <label :for="`${id}-voice`" class="block text-xs text-zinc-400">
            {{ zh ? `选择音色（${matches.length}）` : `Choose a voice (${matches.length})` }}
          </label>
          <select :id="`${id}-voice`" v-model="selection" name="volc_catalog_voice"
            class="mt-1 min-h-9 w-full min-w-0 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-base text-zinc-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400 sm:text-sm">
            <option value="" disabled>{{ zh ? '请选择' : 'Select a voice' }}</option>
            <option v-for="voice in matches" :key="voice.id" :value="voice.id">{{ voice.name }} · {{ voice.id }}</option>
          </select>
        </div>
        <p v-else class="text-xs text-zinc-400">{{ zh ? '没有符合条件的音色。' : 'No matching voices.' }}</p>

        <div v-if="selected" class="min-w-0 space-y-2">
          <p class="break-all font-mono text-[11px] text-zinc-400 sm:hidden">{{ selected.id }}</p>
          <p v-if="selectedTags" class="text-xs text-zinc-400">{{ selectedTags }}</p>
          <p class="break-words text-xs text-zinc-400">
            {{ selected.languages.length
              ? selected.languages.map(languageLabel).join(zh ? '、' : ', ')
              : (zh ? '官方未标明支持语种。' : 'The catalog does not specify supported languages.') }}
          </p>
          <audio v-if="selected.preview_url" :key="selected.id" :src="selected.preview_url"
            :aria-label="zh ? `试听 ${selected.name}` : `Preview ${selected.name}`"
            controls preload="none" class="h-9 w-full max-w-xs" />
          <div class="flex flex-wrap items-center gap-2">
            <button type="button"
              class="min-h-9 rounded-lg border border-zinc-700 px-3 py-1.5 text-xs text-zinc-200 hover:border-zinc-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400"
              @click="applySelection()">
              {{ zh ? '设为默认音色' : 'Use as default voice' }}
            </button>
            <button v-if="language" type="button"
              class="min-h-9 rounded-lg border border-indigo-500/60 px-3 py-1.5 text-xs text-indigo-300 hover:bg-indigo-500/15 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400"
              @click="applySelection(language)">
              {{ zh ? `设为${languageLabel(language)}音色` : `Use for ${languageLabel(language)}` }}
            </button>
          </div>
          <p role="status" class="text-xs text-zinc-400">{{ dirty ? draftNotice : '' }}</p>
        </div>
      </template>
    </div>
  </details>
</template>
