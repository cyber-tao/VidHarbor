<script setup>
import { computed, nextTick, ref, useId, watch } from 'vue'
import { isZh as zh, t } from '../i18n.js'

const draft = defineModel({ type: Object, required: true })
const props = defineProps({
  keyStates: { type: Object, required: true },
  saving: Boolean,
  voiceError: Boolean,
})
const emit = defineEmits(['edit', 'toggle-key'])
const id = useId()
const overrides = ref(null)
const revealed = ref({})
const choiceGroups = computed(() => [
  { key: 'llm_provider', label: zh.value ? '字幕翻译' : 'Subtitle translation', alternative: 'ark', otherLabel: zh.value ? '火山方舟' : 'Volcengine Ark' },
  { key: 'asr_provider', label: zh.value ? '语音识别' : 'Speech recognition', alternative: 'volc', otherLabel: zh.value ? '火山引擎' : 'Volcengine Speech' },
  { key: 'tts_provider', label: zh.value ? '语音合成' : 'Speech synthesis', alternative: 'volc', otherLabel: zh.value ? '火山引擎' : 'Volcengine Speech' },
])
const providerGroups = computed(() => [
  {
    key: 'openai', name: 'OpenAI',
    active: draft.value.llm_provider === 'openai' || draft.value.asr_provider === 'openai' || draft.value.tts_provider === 'openai',
    credentials: [{ key: 'openai_api_key', label: 'OpenAI API Key' }],
    models: [
      { key: 'openai_llm_model', label: zh.value ? '字幕翻译模型' : 'Translation model' },
      { key: 'openai_asr_model', label: zh.value ? '语音识别模型' : 'Transcription model' },
      { key: 'openai_tts_model', label: zh.value ? '语音合成模型' : 'Synthesis model' },
      { key: 'openai_voice', label: zh.value ? '合成音色' : 'Synthesis voice', placeholder: 'marin' },
    ],
  },
  {
    key: 'ark', name: zh.value ? '火山方舟' : 'Volcengine Ark', active: draft.value.llm_provider === 'ark',
    credentials: [{ key: 'ark_api_key', label: zh.value ? '火山方舟 API Key' : 'Volcengine Ark API Key' }],
    models: [{ key: 'ark_llm_model', label: zh.value ? '字幕翻译模型' : 'Translation model' }],
  },
  {
    key: 'volc', name: zh.value ? '火山引擎语音' : 'Volcengine Speech',
    active: draft.value.asr_provider === 'volc' || draft.value.tts_provider === 'volc',
    credentials: [
      {
        key: 'volc_plan_api_key', label: 'Agent Plan API Key',
        hint: zh.value ? '用于豆包语音识别和合成。' : 'For Doubao speech recognition and synthesis.',
      },
      {
        key: 'volc_ast_api_key', label: zh.value ? '同声传译 API Key（可选）' : 'Speech translation API Key (optional)',
        hint: zh.value ? '用于按原声配音。请填写已开通豆包同声传译的密钥。' : 'For dubbing from source audio. Use a key with Doubao Speech Translation enabled.',
      },
    ],
    models: [{ key: 'volc_voice', label: zh.value ? '默认合成音色' : 'Default synthesis voice' }],
  },
])

function edit(field, value) {
  draft.value = { ...draft.value, [field]: value }
  emit('edit', field)
}

function clearOrRestore(key) {
  revealed.value[key] = false
  emit('toggle-key', key)
}

function setOverrides(element) {
  overrides.value = element
}

watch(() => props.keyStates, () => { revealed.value = {} })
watch(() => props.voiceError, async (invalid) => {
  if (!invalid) return
  await nextTick()
  const details = overrides.value?.closest('details')
  if (details) details.open = true
  overrides.value?.focus()
})
</script>

<template>
  <section :aria-labelledby="`${id}-heading`" class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-5">
    <h2 :id="`${id}-heading`" class="mb-3 text-sm font-medium text-zinc-200">
      {{ zh ? '字幕与配音' : 'Subtitles and dubbing' }}
    </h2>
    <fieldset :disabled="saving" class="min-w-0 space-y-4">
      <legend class="sr-only">{{ zh ? '模型提供商和密钥' : 'Model providers and API keys' }}</legend>
      <div class="grid gap-3 sm:grid-cols-3">
        <fieldset v-for="group in choiceGroups" :key="group.key" class="min-w-0 rounded-lg border border-zinc-800 px-3 pb-2">
          <legend class="px-1 text-xs text-zinc-400">{{ group.label }}</legend>
          <div v-for="option in [{ key: 'openai', label: 'OpenAI' }, { key: group.alternative, label: group.otherLabel }]"
            :key="option.key" class="flex items-center gap-2">
            <input :id="`${id}-${group.key}-${option.key}`" type="radio" :name="group.key" :value="option.key"
              :checked="draft[group.key] === option.key" @change="edit(group.key, option.key)"
              class="accent-indigo-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-400" />
            <label :for="`${id}-${group.key}-${option.key}`" class="flex min-h-7 cursor-pointer items-center text-xs text-zinc-300">
              {{ option.label }}
            </label>
          </div>
        </fieldset>
      </div>

      <details v-for="provider in providerGroups" :key="provider.key" :open="provider.active"
        class="rounded-lg border border-zinc-800 px-3">
        <summary class="cursor-pointer rounded-sm py-2.5 text-xs font-medium text-zinc-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400">
          {{ provider.name }}
        </summary>
        <div class="grid gap-3 pb-3 sm:grid-cols-2">
          <div v-for="credential in provider.credentials" :key="credential.key" class="min-w-0 space-y-1.5"
            :class="{ 'sm:col-span-2': provider.credentials.length === 1 }">
            <label :for="`${id}-${credential.key}`" class="block text-xs text-zinc-400">{{ credential.label }}</label>
            <p v-if="credential.hint" :id="`${id}-${credential.key}-hint`" class="text-xs text-zinc-400">
              {{ credential.hint }}
            </p>
            <div class="flex min-w-0 items-stretch gap-2">
              <input :id="`${id}-${credential.key}`" :name="credential.key" :value="draft[credential.key]"
                :type="revealed[credential.key] ? 'text' : 'password'" autocomplete="off" autocorrect="off"
                autocapitalize="none" spellcheck="false"
                :aria-describedby="`${id}-${credential.key}-status${credential.hint ? ` ${id}-${credential.key}-hint` : ''}`"
                @input="edit(credential.key, $event.target.value)"
                class="min-h-9 min-w-0 flex-1 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 font-mono text-sm text-zinc-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400" />
              <button type="button" :aria-controls="`${id}-${credential.key}`"
                :aria-label="`${t(revealed[credential.key] ? 'settings.hideKey' : 'settings.showKey')} · ${credential.label}`"
                @click="revealed[credential.key] = !revealed[credential.key]"
                class="shrink-0 rounded-lg border border-zinc-700 px-2.5 text-xs text-zinc-300 hover:border-indigo-500/60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400">
                {{ t(revealed[credential.key] ? 'settings.hideKey' : 'settings.showKey') }}
              </button>
            </div>
            <div class="flex flex-wrap items-center gap-x-2 text-xs">
              <span :id="`${id}-${credential.key}-status`" class="text-zinc-400">
                {{ keyStates[credential.key].clear ? t('settings.keyClearOnSave') : t(keyStates[credential.key].set ? 'settings.configured' : 'settings.notConfigured') }}
              </span>
              <button v-if="keyStates[credential.key].set" type="button" @click="clearOrRestore(credential.key)"
                class="min-h-7 rounded-sm text-zinc-300 underline underline-offset-2 hover:text-indigo-300 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400">
                {{ keyStates[credential.key].clear ? (zh ? '取消清除' : 'Undo clear') : t('settings.clearSavedKey') }}
              </button>
            </div>
          </div>

          <div v-for="model in provider.models" :key="model.key" class="min-w-0 space-y-1.5">
            <label :for="`${id}-${model.key}`" class="block text-xs text-zinc-400">{{ model.label }}</label>
            <input :id="`${id}-${model.key}`" :name="model.key" type="text" :value="draft[model.key]"
              :placeholder="model.placeholder" autocomplete="off" autocorrect="off" autocapitalize="none"
              spellcheck="false" @input="edit(model.key, $event.target.value)"
              class="min-h-9 w-full min-w-0 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 font-mono text-sm text-zinc-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400" />
          </div>

          <div v-if="provider.key === 'volc'" class="space-y-1.5 sm:col-span-2">
            <label :for="`${id}-voice-overrides`" class="block text-xs text-zinc-400">
              {{ zh ? '按语言指定音色（可选）' : 'Voices by language (optional)' }}
            </label>
            <p :id="`${id}-voice-hint`" class="text-xs text-zinc-400">
              {{ zh ? '每行填写一个语言代码和音色 ID，以等号分隔，例如 en=音色ID。' : 'Enter one language code and voice ID per line, separated by an equals sign, e.g. en=voice_id.' }}
            </p>
            <textarea :id="`${id}-voice-overrides`" :ref="setOverrides" name="volc_voices" :value="draft.volc_voices_text"
              :aria-invalid="voiceError || undefined" :aria-describedby="`${id}-voice-hint${voiceError ? ` ${id}-voice-error` : ''}`"
              rows="2" spellcheck="false" autocomplete="off" autocorrect="off" autocapitalize="none"
              @input="edit('volc_voices_text', $event.target.value)"
              class="w-full resize-y rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-2 font-mono text-sm text-zinc-200 aria-[invalid=true]:border-red-400 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400" />
            <p v-if="voiceError" :id="`${id}-voice-error`" role="alert" class="text-xs text-red-300">
              {{ zh ? '请按“语言代码=音色ID”填写，每个语言代码只填一次。' : 'Use language_code=voice_id and enter each language code only once.' }}
            </p>
          </div>
        </div>
      </details>
    </fieldset>
  </section>
</template>
