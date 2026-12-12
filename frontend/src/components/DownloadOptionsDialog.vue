<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { useMessage } from 'naive-ui'
import { api } from '../api.js'
import { t } from '../i18n.js'

const props = defineProps({
  show: { type: Boolean, default: false },
  urls: { type: Array, default: () => [] },
  title: { type: String, default: '' },
})
const emit = defineEmits(['update:show', 'done'])

const message = useMessage()
const dialog = ref(null)
const submitError = ref('')
const useDefault = ref(true)
const submitting = ref(false)
const form = reactive({ max_height: 1080, sub_langs: '', audio_langs: '', codec: '' })
const defaults = ref(null)

watch(() => props.show, async (v) => {
  if (!v) {
    dialog.value?.close()
    return
  }
  submitError.value = ''
  if (!dialog.value?.open) dialog.value?.showModal()
  if (defaults.value) return
  try {
    const res = await api.getSettings()
    const d = res.settings.download
    defaults.value = d
    form.max_height = d.max_height
    form.sub_langs = d.sub_langs.join(', ')
    form.audio_langs = d.audio_langs.join(', ')
    form.codec = res.settings.library.video_codec
  } catch (e) { submitError.value = e.message }
})

const heights = computed(() => [
  { v: 0, label: t('optionsDialog.bestUnlimited') },
  { v: 2160, label: '2160p 4K' },
  { v: 1440, label: '1440p 2K' },
  { v: 1080, label: '1080p' },
  { v: 720, label: '720p' },
  { v: 480, label: '480p' },
  { v: 360, label: '360p' },
])

const optionsPayload = computed(() => {
  if (useDefault.value) return null
  const opts = { max_height: Number(form.max_height) }
  const subs = form.sub_langs.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
  opts.sub_langs = subs
  const auds = form.audio_langs.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
  opts.audio_langs = auds
  if (form.codec) opts.codec = form.codec
  return opts
})

async function submit() {
  submitting.value = true
  try {
    const res = await api.createTasks(props.urls, optionsPayload.value)
    const extra = res.skipped ? t('optionsDialog.skippedMsg', { n: res.skipped }) : ''
    message.success(t('optionsDialog.addedMsg', { n: res.tasks.length }) + extra)
    emit('update:show', false)
    emit('done', res)
  } catch (e) {
    submitError.value = e.message
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <dialog ref="dialog" class="vh-dialog vh-dialog-sm w-full" :aria-label="title || t('optionsDialog.defaultTitle')"
    @cancel.prevent="!submitting && emit('update:show', false)" @click.self="!submitting && emit('update:show', false)">
    <div class="w-full overflow-hidden rounded-xl border border-zinc-700 bg-zinc-900">
      <div class="flex items-center justify-between border-b border-zinc-800 px-4 py-3">
        <span class="text-sm font-medium text-zinc-100">{{ title || t('optionsDialog.defaultTitle') }}</span>
        <span class="text-xs text-zinc-500">{{ t('optionsDialog.videoCount', { n: urls.length }) }}</span>
      </div>
      <div class="space-y-3.5 p-4">
        <div v-if="submitError" role="alert" class="text-xs text-red-400">{{ submitError }}</div>
        <label class="flex items-center gap-2 text-xs text-zinc-300">
          <input type="checkbox" v-model="useDefault" :disabled="!defaults || submitting" class="accent-indigo-500" />
          {{ t('optionsDialog.useDefault') }}
        </label>
        <template v-if="!useDefault">
          <div class="flex items-center justify-between gap-3">
            <span class="text-xs text-zinc-400">{{ t('optionsDialog.maxHeight') }}</span>
            <select v-model.number="form.max_height" :aria-label="t('optionsDialog.maxHeight')"
              class="rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
              <option v-for="h in heights" :key="h.v" :value="h.v">{{ h.label }}</option>
            </select>
          </div>
          <div class="flex items-center justify-between gap-3">
            <span class="text-xs text-zinc-400">{{ t('optionsDialog.targetCodec') }}</span>
            <select v-model="form.codec" :aria-label="t('optionsDialog.targetCodec')"
              class="rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
              <option value="h265">{{ t('optionsDialog.codecH265') }}</option>
              <option value="h264">{{ t('optionsDialog.codecH264') }}</option>
            </select>
          </div>
          <div>
            <div class="mb-1 text-xs text-zinc-400">{{ t('optionsDialog.subLangs') }}</div>
            <input v-model="form.sub_langs" :aria-label="t('optionsDialog.subLangs')" :placeholder="t('common.noSubtitles')"
              class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-indigo-500" />
          </div>
          <div>
            <div class="mb-1 text-xs text-zinc-400">{{ t('optionsDialog.audioLangs') }}</div>
            <input v-model="form.audio_langs" :aria-label="t('optionsDialog.audioLangs')" :placeholder="t('common.noAudioPreference')"
              class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-indigo-500" />
          </div>
        </template>
      </div>
      <div class="flex justify-end gap-2 border-t border-zinc-800 px-4 py-3">
        <button :disabled="submitting" @click="emit('update:show', false)"
          class="rounded-lg border border-zinc-700 px-3.5 py-1.5 text-xs text-zinc-300 hover:border-zinc-500">{{ t('optionsDialog.cancel') }}</button>
        <button :disabled="submitting || !urls.length" @click="submit"
          class="rounded-lg bg-indigo-500 px-4 py-1.5 text-xs font-medium text-white hover:bg-indigo-400 disabled:opacity-40">
          {{ submitting ? t('optionsDialog.submitting') : t('optionsDialog.startDownload') }}
        </button>
      </div>
    </div>
  </dialog>
</template>
