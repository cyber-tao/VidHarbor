<script setup>
import { computed, nextTick, reactive, ref, useId, watch } from 'vue'
import { api } from '../api.js'
import { isZh as zh, t } from '../i18n.js'
import VolcVoiceCatalog from './VolcVoiceCatalog.vue'

const draft = defineModel({ type: Object, required: true })
const props = defineProps({
  keyStates: { type: Object, required: true },
  saving: Boolean,
  dirty: Boolean,
  invalidField: { type: String, default: '' },
})
const emit = defineEmits(['edit', 'toggle-key'])
const id = useId()
const validationFields = {}
const revealed = ref({})
const testResults = reactive({})
const customVoiceAuthorized = ref(false)
const voiceError = computed(() => props.invalidField === 'volc_voices_text')
const hasVolcVoiceCatalog = computed(() => ['seed-tts-2.0', 'doubao-seed-tts-2.0']
  .includes(draft.value.volc_tts_model.trim().toLowerCase()))
const temperatureError = computed(() => props.invalidField === 'volc_llm_temperature')
const translationProtocols = [
  { value: 'chat_completions', label: 'Chat Completions API' },
  { value: 'responses', label: 'Responses API' },
]
const speechTranslationProtocols = computed(() => [
  {
    value: 'realtime_translate', label: 'Realtime Translation',
    hint: zh.value ? '使用专用 Realtime 接口，根据原声调整译声的表达。'
      : 'Uses the dedicated Realtime endpoint and adapts delivery to the source speech.',
  },
  {
    value: 'chat_audio', label: 'Chat Audio',
    hint: zh.value ? '通过 Chat Completions 直接翻译音频，使用固定合成音色。'
      : 'Uses Chat Completions to translate audio with a fixed synthesized voice.',
  },
])
const planModels = [
  'ark-code-latest', 'doubao-seed-2.1-pro', 'doubao-seed-2.1-lite', 'doubao-seed-evolving',
  'glm-5.4', 'kimi-k3.1-pro', 'deepseek-v4.1-flash',
]
const capabilities = ['llm', 'asr', 'tts', 'interpret', 'vision']
const testCapabilityByScope = { voice: 'tts', voices: 'tts', chat: 'interpret' }
const providerChoices = computed(() => [
  { key: 'auto', label: zh.value ? '自动选择' : 'Auto' },
  { key: 'openai', label: 'OpenAI' },
  { key: 'volc', label: 'Agent Plan' },
])
const choiceGroups = computed(() => [
  { key: 'llm_provider', label: zh.value ? '默认字幕翻译' : 'Default subtitle translation' },
  { key: 'asr_provider', label: zh.value ? '默认语音识别' : 'Default speech recognition' },
  { key: 'tts_provider', label: zh.value ? '默认语音合成' : 'Default speech synthesis' },
])
const recognitionOptions = computed(() => [
  { key: 'volc_asr_punctuation', label: zh.value ? '添加标点' : 'Add punctuation' },
  { key: 'volc_asr_normalize_numbers', label: zh.value ? '将数字转为书面格式' : 'Normalize numbers' },
  { key: 'volc_asr_smooth', label: zh.value ? '减少语气词和重复词' : 'Reduce filler words and repetitions' },
])
const synthesisScales = computed(() => [
  { key: 'volc_tts_speed', label: zh.value ? '语速倍率' : 'Speaking rate', min: 0.5, max: 2, step: 0.01 },
  { key: 'volc_tts_pitch', label: zh.value ? '音高偏移' : 'Pitch shift', min: -12, max: 12, step: 1, pitch: true },
  { key: 'volc_tts_volume', label: zh.value ? '音量倍率' : 'Volume', min: 0.5, max: 2, step: 0.01 },
])
const providerGroups = computed(() => [
  {
    key: 'openai', name: 'OpenAI', active: true,
    credentials: [{ key: 'openai_api_key', label: 'OpenAI API Key' }],
    models: [
      {
        key: 'openai_base_url', label: zh.value ? 'API 基础地址' : 'API base URL', type: 'url', wide: true,
        hint: zh.value ? '用于所有 OpenAI 服务。' : 'Applies to all OpenAI services.',
      },
      {
        key: 'openai_llm_protocol', label: zh.value ? '字幕翻译协议' : 'Subtitle translation protocol',
        options: translationProtocols,
      },
      {
        key: 'openai_llm_model', label: zh.value ? '字幕翻译模型' : 'Translation model', capability: 'llm',
        suggestions: ['gpt-6-luna', 'gpt-6.2-sol', 'gpt-6.2-astra'],
      },
      {
        key: 'openai_asr_model', label: zh.value ? '语音识别模型' : 'Transcription model', capability: 'asr',
        suggestions: ['gpt-transcribe'],
      },
      {
        key: 'openai_tts_model', label: zh.value ? '语音合成模型' : 'Synthesis model', capability: 'tts',
        suggestions: ['gpt-realtime-2.1-mini', 'gpt-realtime-2.1'],
      },
      { key: 'openai_voice', label: zh.value ? '合成音色' : 'Synthesis voice', placeholder: 'marin' },
      {
        key: 'openai_interpret_protocol', label: zh.value ? '原声传译协议' : 'Direct speech translation protocol',
        choices: speechTranslationProtocols.value, wide: true,
      },
      draft.value.openai_interpret_protocol === 'chat_audio'
        ? {
            key: 'openai_chat_audio_model', label: zh.value ? 'Chat Audio 模型' : 'Chat Audio model',
            capability: 'interpret', suggestions: ['gpt-audio-1.5'],
          }
        : {
            key: 'openai_interpret_model', label: zh.value ? 'Realtime Translation 模型' : 'Realtime Translation model',
            capability: 'interpret', suggestions: ['gpt-realtime-translate'],
          },
    ],
  },
  {
    key: 'volc', name: zh.value ? '火山引擎 Agent Plan' : 'Volcengine Agent Plan',
    active: choiceGroups.value.some(({ key }) => draft.value[key] === 'volc')
      || (!props.keyStates.openai_api_key.set && props.keyStates.volc_plan_api_key.set
        && choiceGroups.value.some(({ key }) => draft.value[key] === 'auto')),
    credentials: [
      {
        key: 'volc_plan_api_key', label: 'Agent Plan API Key',
        hint: zh.value ? '字幕翻译通过 Agent Plan 专用接口调用，语音识别和合成共用此密钥。'
          : 'Subtitle translation uses the dedicated Agent Plan endpoint. Speech recognition and synthesis share this key.',
      },
    ],
    models: [
      { key: 'volc_llm_protocol', label: zh.value ? '字幕翻译协议' : 'Subtitle translation protocol', options: translationProtocols },
      {
        key: 'volc_llm_model', label: zh.value ? '字幕翻译模型' : 'Translation model', capability: 'llm', suggestions: planModels,
        hint: zh.value ? '可选择模型别名，也可输入套餐支持的模型名。ark-code-latest 自动选择模型。'
          : 'Choose a model alias or enter a model supported by your plan. ark-code-latest selects a model automatically.',
      },
      {
        key: 'volc_asr_model', label: zh.value ? '语音识别模型' : 'Transcription model', capability: 'asr',
        suggestions: ['doubao-seed-asr-2.0', 'volc.seedasr.sauc.duration'],
      },
      {
        key: 'volc_tts_model', label: zh.value ? '语音合成模型' : 'Synthesis model', capability: 'tts',
        suggestions: ['doubao-seed-tts-2.0', 'seed-tts-2.0'],
      },
      {
        key: 'volc_voice_match_model', label: zh.value ? '音色匹配模型' : 'Voice matching model',
        capability: 'interpret', suggestions: ['doubao-seed-2.1-lite', 'doubao-seed-2.1-pro'],
        hint: zh.value ? '听取原声对白，并结合角色画像与语言偏好匹配目标语种音色。'
          : 'Analyzes dialogue audio and matches target-language preset voices to speaker profiles.',
      },
      {
        key: 'volc_vision_model', label: zh.value ? '说话人视觉分析模型' : 'Visual speaker analysis model',
        capability: 'vision', suggestions: ['doubao-seed-2.1-lite', 'doubao-seed-2.1-pro'],
        hint: zh.value ? '抽帧识别说话人出镜画面中的性别、年龄与角色，并与音频模型、ASR 上下文融合。'
          : 'Samples speaking-time frames to identify gender, age, and role alongside audio & ASR context.',
      },
    ],
  },
])

function edit(field, value) {
  invalidateTestResults(field)
  draft.value = { ...draft.value, [field]: value }
  emit('edit', field)
}

function selectVolcVoice(voice, language) {
  if (!language) {
    if (draft.value.volc_voice !== voice) edit('volc_voice', voice)
    return
  }

  const current = draft.value.volc_voices_text
  const lines = current ? current.split(/\r?\n/) : []
  const index = lines.findIndex(line => {
    const separator = line.indexOf('=')
    return separator >= 0 && line.slice(0, separator).trim().toLowerCase().replaceAll('_', '-') === language
  })
  const entry = `${language}=${voice}`
  if (index >= 0) lines[index] = entry
  else lines.push(entry)
  const next = lines.join('\n')
  if (next !== current) edit('volc_voices_text', next)
}

function editTemperature(input) {
  edit('volc_llm_temperature', input.value === '' && !input.validity.badInput ? null : input.valueAsNumber)
}

function scaleValue(scale) {
  const value = draft.value[scale.key]
  if (!scale.pitch) return `${value}×`
  return `${value > 0 ? '+' : ''}${value} ${zh.value ? '半音' : 'semitones'}`
}

function clearOrRestore(key) {
  invalidateTestResults(key)
  revealed.value[key] = false
  emit('toggle-key', key)
}

function invalidateTestResults(field) {
  const [provider, scope] = field.split('_')
  if (provider !== 'openai' && provider !== 'volc') return
  const capability = field === 'volc_voice_match_model' ? 'interpret' : testCapabilityByScope[scope] || scope
  const affectedCapabilities = capabilities.includes(capability) ? [capability] : capabilities
  if (provider === 'openai' && affectedCapabilities.includes('tts')) customVoiceAuthorized.value = false
  if (provider === 'openai' && affectedCapabilities.includes('interpret')) delete testResults.openai_chat_audio_model
  if (provider === 'volc' && (
    field === 'volc_llm_protocol' || affectedCapabilities.includes('tts') || affectedCapabilities.includes('interpret')
  )) delete testResults.volc_voice_match_model
  if (provider === 'volc' && field === 'volc_plan_api_key') {
    delete testResults.volc_vision_model
  }
  for (const affected of affectedCapabilities) {
    delete testResults[`${provider}_${affected}_model`]
  }
}

function requiresTestAuthorization(model) {
  return model.key === 'openai_tts_model' && draft.value.openai_voice.trim().startsWith('voice_')
}

async function testModel(provider, model) {
  const customVoice = requiresTestAuthorization(model)
  if (props.saving || props.dirty || testResults[model.key]?.pending || (customVoice && !customVoiceAuthorized.value)) return
  const token = Symbol()
  testResults[model.key] = { token, pending: true }
  let result
  try {
    result = await api.testLocalization(provider, model.capability, customVoice ? customVoiceAuthorized.value : undefined)
  } catch (error) {
    result = { ok: false, detail: error.message }
  }
  if (testResults[model.key]?.token === token) testResults[model.key] = result
}

function registerValidationField(field, element) {
  validationFields[field] = element
}

watch(() => props.keyStates, () => { revealed.value = {} })
watch(() => draft.value.openai_interpret_protocol, () => invalidateTestResults('openai_interpret_protocol'))
watch(() => props.invalidField, async (field) => {
  if (!field) return
  await nextTick()
  const input = validationFields[field]
  const details = input?.closest('details')
  if (details) details.open = true
  input?.focus()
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
        <fieldset v-for="group in choiceGroups" :key="group.key" :aria-describedby="`${id}-auto-provider`"
          class="min-w-0 rounded-lg border border-zinc-800 px-3 pb-2">
          <legend class="px-1 text-xs text-zinc-400">{{ group.label }}</legend>
          <div v-for="option in providerChoices" :key="option.key" class="flex items-center gap-2">
            <input :id="`${id}-${group.key}-${option.key}`" type="radio" :name="group.key" :value="option.key"
              :checked="draft[group.key] === option.key" @change="edit(group.key, option.key)"
              class="accent-indigo-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-400" />
            <label :for="`${id}-${group.key}-${option.key}`" class="flex min-h-7 cursor-pointer items-center text-xs text-zinc-300">
              {{ option.label }}
            </label>
          </div>
        </fieldset>
      </div>
      <p :id="`${id}-auto-provider`" class="text-xs text-zinc-400">
        {{ zh ? '自动选择优先使用已配置密钥的 OpenAI，其次使用 Agent Plan。' : 'Auto uses OpenAI when its key is configured, then Agent Plan.' }}
      </p>
      <p :id="`${id}-test-notice`" class="text-xs text-zinc-400">
        {{ dirty ? (zh ? '请先保存更改，再测试模型。' : 'Save your changes before testing a model.')
          : (zh ? '模型测试使用已保存的配置。' : 'Model tests use saved settings.') }}
      </p>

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

          <div v-for="model in provider.models" :key="model.key" class="min-w-0 space-y-1.5"
            :class="{ 'sm:col-span-2': model.wide }">
            <fieldset v-if="model.choices" class="min-w-0 rounded-lg border border-zinc-800 px-3 pb-2">
              <legend class="px-1 text-xs text-zinc-400">{{ model.label }}</legend>
              <div class="grid gap-x-4 sm:grid-cols-2">
                <div v-for="option in model.choices" :key="option.value" class="flex min-h-12 min-w-0 items-start gap-2 py-2">
                  <input :id="`${id}-${model.key}-${option.value}`" :name="model.key" :value="option.value" type="radio"
                    :checked="draft[model.key] === option.value"
                    :aria-describedby="`${id}-${model.key}-${option.value}-hint`"
                    @change="edit(model.key, option.value)"
                    class="mt-0.5 accent-indigo-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-400" />
                  <div class="space-y-0.5 text-xs">
                    <label :for="`${id}-${model.key}-${option.value}`" class="cursor-pointer text-zinc-200">
                      {{ option.label }}
                    </label>
                    <p :id="`${id}-${model.key}-${option.value}-hint`" class="text-zinc-400">{{ option.hint }}</p>
                  </div>
                </div>
              </div>
            </fieldset>
            <template v-else>
              <label :for="`${id}-${model.key}`" class="block text-xs text-zinc-400">{{ model.label }}</label>
              <p v-if="model.hint" :id="`${id}-${model.key}-hint`" class="text-xs text-zinc-400">{{ model.hint }}</p>
              <select v-if="model.options" :id="`${id}-${model.key}`" :name="model.key" :value="draft[model.key]"
                @change="edit(model.key, $event.target.value)"
                class="min-h-9 w-full min-w-0 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 text-sm text-zinc-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400">
                <option v-for="option in model.options" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
              <input v-else :id="`${id}-${model.key}`" :name="model.key" :type="model.type || 'text'" :value="draft[model.key]"
                :list="model.suggestions ? `${id}-${model.key}-options` : undefined"
                :placeholder="model.placeholder" :aria-describedby="model.hint ? `${id}-${model.key}-hint` : undefined"
                autocomplete="off" autocorrect="off" autocapitalize="none"
                spellcheck="false" @input="edit(model.key, $event.target.value)"
                class="min-h-9 w-full min-w-0 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 font-mono text-sm text-zinc-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400" />
              <datalist v-if="model.suggestions" :id="`${id}-${model.key}-options`">
                <option v-for="alias in model.suggestions" :key="alias" :value="alias" />
              </datalist>
            </template>
            <div v-if="model.capability" class="space-y-1.5">
              <label v-if="requiresTestAuthorization(model)" class="flex min-h-7 items-center gap-2 text-xs text-zinc-300">
                <input v-model="customVoiceAuthorized" type="checkbox" class="accent-indigo-500" />
                <span>{{ zh ? '我有权使用此自定义音色。' : 'I have permission to use this custom voice.' }}</span>
              </label>
              <button type="button"
                :disabled="dirty || saving || testResults[model.key]?.pending || (requiresTestAuthorization(model) && !customVoiceAuthorized)"
                :aria-label="`${zh ? '测试' : 'Test'} ${provider.name} ${model.label}`"
                :aria-describedby="`${id}-test-notice`" @click="testModel(provider.key, model)"
                class="min-h-8 rounded-lg border border-zinc-700 px-2.5 text-xs text-zinc-300 hover:border-indigo-500/60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400 disabled:opacity-40">
                {{ zh ? '测试' : 'Test' }}
              </button>
              <div role="status" class="break-words text-xs">
                <span v-if="testResults[model.key]?.pending" class="text-zinc-400">{{ zh ? '正在测试…' : 'Testing…' }}</span>
                <template v-else-if="testResults[model.key]">
                  <span :class="testResults[model.key].ok ? 'text-emerald-300' : 'text-red-300'">
                    {{ testResults[model.key].ok ? (zh ? '测试通过' : 'Test passed') : (zh ? '测试失败' : 'Test failed') }}
                  </span>
                  <span v-if="testResults[model.key].model" class="text-zinc-300"> · {{ testResults[model.key].model }}</span>
                  <p v-if="testResults[model.key].detail" class="text-zinc-400">{{ testResults[model.key].detail }}</p>
                </template>
              </div>
            </div>
          </div>

          <div v-if="provider.key === 'volc'" class="min-w-0 space-y-1.5 sm:col-span-2">
            <label :for="`${id}-temperature`" class="block text-xs text-zinc-400">{{ zh ? '翻译采样温度（可选）' : 'Translation temperature (optional)' }}</label>
            <p :id="`${id}-temperature-hint`" class="text-xs text-zinc-400">
              {{ zh ? '留空使用模型默认值，是否支持调节取决于模型。' : 'Leave blank to use the model default. Availability depends on the model.' }}
            </p>
            <input :id="`${id}-temperature`" :ref="element => registerValidationField('volc_llm_temperature', element)"
              name="volc_llm_temperature" type="number" min="0" max="2" step="0.01"
              :value="Number.isFinite(draft.volc_llm_temperature) ? draft.volc_llm_temperature : ''"
              :aria-invalid="temperatureError || undefined" :aria-describedby="`${id}-temperature-hint${temperatureError ? ` ${id}-temperature-error` : ''}`"
              @input="editTemperature($event.target)"
              class="min-h-9 w-full max-w-40 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 font-mono text-sm text-zinc-200 aria-[invalid=true]:border-red-400 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400" />
            <p v-if="temperatureError" :id="`${id}-temperature-error`" role="alert" class="text-xs text-red-300">
              {{ zh ? '请输入 0 至 2 之间的数值，或留空。' : 'Enter a value between 0 and 2, or leave the field blank.' }}
            </p>
          </div>

          <fieldset v-if="provider.key === 'volc'" class="min-w-0 space-y-2 border-t border-zinc-800 pt-2 sm:col-span-2">
            <legend class="pr-2 text-xs font-medium text-zinc-300">{{ zh ? '语音识别与角色理解' : 'Speech recognition & speaker profiling' }}</legend>
            <div class="flex flex-wrap gap-x-4 gap-y-1">
              <div class="flex min-w-0 items-center gap-2">
                <input :id="`${id}-enable_visual_speaker_analysis`" name="enable_visual_speaker_analysis" type="checkbox"
                  :checked="draft.enable_visual_speaker_analysis"
                  @change="edit('enable_visual_speaker_analysis', $event.target.checked)"
                  class="accent-indigo-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400" />
                <label :for="`${id}-enable_visual_speaker_analysis`" class="flex min-h-7 cursor-pointer items-center text-xs text-zinc-300">
                  {{ zh ? '默认启用说话时刻视觉抽帧协同识别角色（性别/年龄/出镜判断）' : 'Enable speaking-time frame sampling for multimodal speaker profiling' }}
                </label>
              </div>
              <div v-for="option in recognitionOptions" :key="option.key" class="flex min-w-0 items-center gap-2">
                <input :id="`${id}-${option.key}`" :name="option.key" type="checkbox" :checked="draft[option.key]"
                  @change="edit(option.key, $event.target.checked)" class="accent-indigo-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400" />
                <label :for="`${id}-${option.key}`" class="flex min-h-7 cursor-pointer items-center text-xs text-zinc-300">{{ option.label }}</label>
              </div>
            </div>
          </fieldset>

          <fieldset v-if="provider.key === 'volc'" class="min-w-0 space-y-3 border-t border-zinc-800 pt-2 sm:col-span-2">
            <legend class="pr-2 text-xs font-medium text-zinc-300">{{ zh ? '语音合成' : 'Speech synthesis' }}</legend>
            <div class="min-w-0 space-y-1.5 sm:max-w-md">
              <label :for="`${id}-volc-voice`" class="block text-xs text-zinc-400">{{ zh ? '默认合成音色 ID' : 'Default synthesis voice ID' }}</label>
              <input :id="`${id}-volc-voice`" name="volc_voice" type="text" :value="draft.volc_voice"
                autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false"
                @input="edit('volc_voice', $event.target.value)"
                class="min-h-9 w-full min-w-0 rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 font-mono text-sm text-zinc-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400" />
            </div>
            <VolcVoiceCatalog v-if="hasVolcVoiceCatalog" :dirty="dirty" @select="selectVolcVoice" />
            <div class="grid gap-3 sm:grid-cols-3">
              <div v-for="scale in synthesisScales" :key="scale.key" class="min-w-0">
                <div class="flex items-baseline justify-between gap-2 text-xs">
                  <label :for="`${id}-${scale.key}`" class="text-zinc-400">{{ scale.label }}</label>
                  <span class="shrink-0 font-mono text-zinc-200" aria-hidden="true">{{ scaleValue(scale) }}</span>
                </div>
                <input :id="`${id}-${scale.key}`" :name="scale.key" type="range" :min="scale.min" :max="scale.max"
                  :step="scale.step" :value="draft[scale.key]" :aria-valuetext="scaleValue(scale)"
                  @input="edit(scale.key, Number($event.target.value))"
                  class="min-h-8 w-full cursor-pointer accent-indigo-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-400" />
              </div>
            </div>
          </fieldset>

          <div v-if="provider.key === 'volc'" class="space-y-1.5 sm:col-span-2">
            <label :for="`${id}-voice-overrides`" class="block text-xs text-zinc-400">
              {{ zh ? '按语言指定音色（可选）' : 'Voices by language (optional)' }}
            </label>
            <p :id="`${id}-voice-hint`" class="text-xs text-zinc-400">
              {{ zh ? '每行填写一个语言代码和音色 ID，以等号分隔，例如 en=音色ID。' : 'Enter one language code and voice ID per line, separated by an equals sign, e.g. en=voice_id.' }}
            </p>
            <textarea :id="`${id}-voice-overrides`" :ref="element => registerValidationField('volc_voices_text', element)"
              name="volc_voices" :value="draft.volc_voices_text"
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
