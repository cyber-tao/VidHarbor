<script setup>
import { computed, ref } from 'vue'
import { useMessage } from 'naive-ui'
import { api } from '../api.js'
import { fmtDateTime, languageLabel, platformLabel } from '../format.js'
import { t } from '../i18n.js'

const message = useMessage()
const dialog = ref(null)
const rows = ref([])
const draft = ref(null)
const accounts = ref({})
const busy = ref(false)
const error = ref('')

const destinations = computed(() => (draft.value?.plan.targets || []).map(target => {
  const platform = target.platform
  const account = accounts.value[platform]
  const visibility = target.visibility || (platform === 'bilibili' ? 'draft' : 'private')
  const subtitles = target.subtitle_mode || (['bilibili', 'youtube'].includes(platform) ? 'native' : 'burn_in')
  return {
    ...target,
    ready: account?.ready && draft.value.accounts[platform] === account.account_revision,
    identity: [platformLabel(platform), account?.nickname || t('uploads.dialog.accountUnknown'),
      t('uploads.account.' + (account?.account_source || 'none'))].join(' · '),
    publication: [t('uploads.visibilities.' + visibility), target.scheduled_at && fmtDateTime(target.scheduled_at),
      t('uploads.subtitleModes.' + subtitles)].filter(Boolean).join(' · '),
  }
}))

async function open() {
  dialog.value.showModal()
  busy.value = true
  rows.value = []
  error.value = ''
  try {
    rows.value = (await api.pendingAgentReviews()).items
  } catch (e) { error.value = e.message }
  finally { busy.value = false }
}

async function select(id) {
  busy.value = true
  error.value = ''
  try {
    const [row, platforms] = await Promise.all([api.agentReview(id), api.uploadPlatforms()])
    if (row.status !== 'pending_review') throw new Error(t('uploads.agent.unavailable'))
    accounts.value = platforms.readiness
    draft.value = row
  } catch (e) { error.value = e.message }
  finally { busy.value = false }
}

function close() {
  if (busy.value) return
  draft.value = null
  dialog.value.close()
}

async function decide(approve) {
  const row = draft.value
  if (!row || busy.value) return
  const prompt = approve
    ? [t('uploads.agent.confirm'), ...destinations.value.map(d => [d.identity, d.title, d.publication].join('\n'))].join('\n\n')
    : t('uploads.agent.cancel')
  if (!window.confirm(prompt)) return
  busy.value = true
  try {
    if (approve) await api.approveAgentReview(row)
    else await api.cancelAgentReview(row.id)
    message.success(t(approve ? 'uploads.agent.submitted' : 'uploads.agent.canceled'))
    rows.value = rows.value.filter(r => r.id !== row.id)
    draft.value = null
    error.value = ''
  } catch (e) { error.value = e.message }
  finally { busy.value = false }
}
</script>

<template>
  <button type="button" class="min-h-10 rounded-xl border border-zinc-700 px-4 text-xs font-medium text-zinc-200 hover:bg-zinc-800" @click="open">
    {{ t('uploads.agent.title') }}
  </button>
  <dialog ref="dialog" class="vh-dialog w-full" aria-labelledby="review-title" @cancel.prevent="close">
    <div class="flex max-h-[min(90dvh,860px)] flex-col overflow-hidden rounded-2xl border border-zinc-700 bg-zinc-900 text-sm text-zinc-100">
      <header class="flex shrink-0 items-center justify-between gap-2 border-b border-zinc-800 px-4 py-3">
        <h2 id="review-title" class="font-semibold">{{ t('uploads.agent.title') }}</h2>
        <button type="button" :disabled="busy" :aria-label="t('localization.closeForm')" class="min-h-8 px-2 text-zinc-400 hover:text-zinc-100" @click="close">✕</button>
      </header>
      <div class="space-y-3 overflow-y-auto p-4" :key="draft?.id">
        <p v-if="error" role="alert" class="text-red-400">{{ error }}</p>
        <template v-if="draft">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <button type="button" class="text-xs text-indigo-300" :disabled="busy" @click="draft = null; error = ''">← {{ t('common.backToList') }}</button>
            <div class="flex gap-3 text-xs text-indigo-300">
              <a :href="draft.source_url" target="_blank" rel="noopener noreferrer">{{ t('uploads.agent.source') }} ↗</a>
              <a v-if="draft.review" :href="draft.review.srt + '?download=true'">{{ t('uploads.agent.subtitles') }} ↓</a>
            </div>
          </div>
          <div>
            <p class="font-medium">{{ draft.topic }} · {{ languageLabel(draft.target_language) }}</p>
            <p class="mt-1 text-xs text-zinc-400">{{ draft.source }} · {{ fmtDateTime(draft.created_at) }}</p>
          </div>
          <video v-if="draft.review" :src="draft.review.mp4 || draft.original" controls preload="metadata" class="max-h-[33dvh] w-full rounded-xl bg-black">
            <track kind="subtitles" :src="draft.review.vtt" :srclang="draft.target_language" default />
          </video>
          <p v-else role="alert" class="text-amber-300">{{ t('uploads.agent.missing') }}</p>
          <p v-if="draft.reason" class="text-xs text-amber-300">{{ t('uploads.agent.quality') }}</p>
          <section v-for="d in destinations" :key="d.platform" class="space-y-1.5 rounded-xl border border-zinc-700 p-3">
            <p class="text-xs text-zinc-400">{{ d.identity }}</p>
            <p class="text-xs text-indigo-300">{{ d.publication }}</p>
            <h3 class="font-medium">{{ d.title }}</h3>
            <p v-if="d.description" class="whitespace-pre-wrap text-xs text-zinc-300">{{ d.description }}</p>
            <p v-if="d.tags?.length" class="text-xs text-zinc-400">{{ d.tags.map(tag => '#' + tag).join(' ') }}</p>
            <p v-if="!d.ready" class="text-amber-300">{{ t('uploads.agent.account') }}</p>
          </section>
          <p class="text-xs leading-5 text-zinc-400">{{ t('uploads.agent.local') }}</p>
        </template>
        <p v-else-if="busy" class="text-zinc-400">{{ t('common.loading') }}</p>
        <p v-else-if="!rows.length && !error" class="py-6 text-center text-zinc-400">{{ t('uploads.agent.empty') }}</p>
        <template v-else>
          <button v-for="row in rows" :key="row.id" type="button" :disabled="busy" @click="select(row.id)"
            class="block w-full rounded-xl border border-zinc-800 p-3 text-left hover:border-indigo-500">
            <span class="block font-medium">{{ row.topic }}</span>
            <span class="mt-1 block text-xs text-zinc-400">{{ row.platforms.map(p => platformLabel(p)).join(' · ') }} · {{ languageLabel(row.target_language) }} · {{ fmtDateTime(row.created_at) }}</span>
          </button>
        </template>
      </div>
      <footer v-if="draft" class="flex shrink-0 flex-wrap justify-end gap-2 border-t border-zinc-800 p-3 text-xs">
        <button type="button" class="min-h-10 rounded-lg border border-zinc-700 px-3" :disabled="busy" @click="decide(false)">{{ t('uploads.agent.reject') }}</button>
        <button type="button" class="min-h-10 rounded-lg bg-indigo-500 px-4 font-medium text-white disabled:opacity-50"
          :disabled="busy || !draft.review || !destinations.length || destinations.some(d => !d.ready)" @click="decide(true)">
          {{ t('uploads.agent.approve') }}
        </button>
      </footer>
    </div>
  </dialog>
</template>
