<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../api.js'
import { PLATFORM_OPTIONS as PLATFORM_TABS, fmtCount, fmtDuration } from '../format.js'
import { t, tBadgeLabel, tCategory, tPeriod, tPublished } from '../i18n.js'
import DownloadOptionsDialog from '../components/DownloadOptionsDialog.vue'

const router = useRouter()

const platform = ref('bilibili')
const category = ref('')
const period = ref('')
const data = ref(null)
const loading = ref(false)
const selected = ref({})   // url -> item
const customText = ref('')
const showOptions = ref(false)

let sequence = 0
const loadError = ref('')
let requested
async function load(p, cat, per = '', refresh = false) {
  const seq = ++sequence
  requested = [p, cat, per, refresh]
  loadError.value = ''
  data.value = null
  selected.value = {}
  showOptions.value = false
  loading.value = true
  try {
    const next = await api.getCharts(p, cat, per, refresh)
    if (seq !== sequence) return
    data.value = next
    category.value = data.value.category
    period.value = data.value.period
  } catch (e) {
    if (seq === sequence) loadError.value = e.message
  } finally {
    if (seq === sequence) loading.value = false
  }
}

onMounted(() => load(platform.value, ''))
watch(platform, p => { category.value = period.value = ''; load(p, '') }, { flush: 'sync' })

function pickCategory(cat) { load(platform.value, cat.id) }
function pickPeriod(p) { load(platform.value, category.value, p.id) }
function applyCustom() {
  const kw = customText.value.trim()
  if (!kw) return
  load(platform.value, `custom:${kw}`, period.value)
  customText.value = ''
}

const items = computed(() => data.value?.items ?? [])
const currentCategory = computed(() =>
  (data.value?.categories ?? []).find((c) => category.value.startsWith('custom:') ? c.allow_custom : c.id === category.value))
const periods = computed(() => currentCategory.value?.periods ?? [])
const allowCustom = computed(() =>
  (data.value?.categories ?? []).some((c) => c.allow_custom))
const customPlaceholder = computed(() =>
  platform.value === 'tiktok' ? t('charts.customTiktok')
  : platform.value === 'douyin' ? t('charts.customDouyin')
  : t('charts.customKeyword'))
const selectedUrls = computed(() => Object.values(selected.value).map((i) => i.url))
const downloadableItems = computed(() => items.value.filter((i) => i.downloadable))
const allSelected = computed(() =>
  downloadableItems.value.length > 0 &&
  downloadableItems.value.every((i) => selected.value[i.url]),
)

const LABEL_STYLES = {
  爆: 'bg-red-500/90 text-white',
  热: 'bg-orange-500/90 text-white',
  新: 'bg-sky-500/90 text-white',
  首发: 'bg-violet-500/90 text-white',
}

function toggle(url) {
  const next = { ...selected.value }
  if (next[url]) delete next[url]
  else next[url] = items.value.find((i) => i.url === url)
  selected.value = next
}
function toggleAll() {
  if (allSelected.value) selected.value = {}
  else {
    const next = {}
    for (const i of downloadableItems.value) next[i.url] = i
    selected.value = next
  }
}

function startDownload() {
  if (!selectedUrls.value.length) return
  showOptions.value = true
}
function onDownloadDone() {
  router.push('/tasks')
}

function onCardClick(item) {
  if (platform.value === 'douyin' && !item.downloadable) {
    load(platform.value, `custom:${item.title}`)
    return
  }
  window.open(item.url, '_blank', 'noopener')
}

function backToHot() {
  load(platform.value, 'hot')
}
</script>

<template>
  <div class="mx-auto w-full min-w-0 max-w-6xl space-y-4 p-3 sm:p-6">
    <div class="flex flex-wrap items-center gap-3">
      <h1 class="text-xl font-semibold">{{ t('charts.title') }}</h1>
      <div class="flex flex-wrap gap-1 rounded-lg border border-zinc-800 bg-zinc-900/70 p-1">
        <button v-for="p in PLATFORM_TABS" :key="p.id" @click="platform = p.id"
          class="rounded-md px-3 py-1.5 text-xs font-medium transition-colors"
          :class="platform === p.id ? 'bg-indigo-500 text-white' : 'text-zinc-400 hover:text-zinc-200'">
          {{ p.label }}
        </button>
      </div>
      <div class="ml-auto flex flex-wrap items-center gap-2">
        <button @click="load(platform, category, period, true)" :disabled="loading"
          class="rounded-lg border border-zinc-700 px-3 py-1.5 text-xs text-zinc-300 hover:border-zinc-500 disabled:opacity-40">
          {{ loading ? t('charts.refreshing') : t('charts.refresh') }}
        </button>
        <button @click="startDownload" :disabled="!selectedUrls.length"
          class="rounded-lg bg-indigo-500 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-indigo-400 disabled:cursor-not-allowed disabled:opacity-40">
          {{ t('charts.downloadSelected', { n: selectedUrls.length }) }}
        </button>
      </div>
    </div>

    <!-- Categories + Custom Search -->
    <div v-if="data?.categories?.length" class="flex flex-wrap items-center gap-2">
      <button v-for="c in data.categories" :key="c.id" @click="pickCategory(c)"
        class="rounded-full border px-3 py-1 text-xs transition-colors"
        :class="category === c.id
          ? 'border-indigo-500 bg-indigo-500/15 text-indigo-300'
          : 'border-zinc-700 text-zinc-400 hover:border-zinc-500 hover:text-zinc-200'">
        {{ tCategory(platform, c.id, c.name) }}
      </button>
      <form v-if="allowCustom" @submit.prevent="applyCustom" class="flex items-center gap-1.5">
        <input v-model="customText" :placeholder="customPlaceholder"
          class="w-40 rounded-full border border-zinc-700 bg-zinc-950 px-3 py-1 text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-indigo-500" />
        <button type="submit" :disabled="!customText.trim()"
          class="rounded-full border border-zinc-700 px-3 py-1 text-xs text-zinc-300 hover:border-indigo-500/60 hover:text-indigo-300 disabled:opacity-40">
          {{ t('charts.searchBtn') }}
        </button>
      </form>
      <span class="ml-auto self-center text-[10px] text-zinc-600">{{ t('charts.hint') }}</span>
      <button v-if="downloadableItems.length" @click="toggleAll"
        class="text-xs text-zinc-500 hover:text-indigo-300">
        {{ allSelected ? t('charts.deselectAll') : t('charts.selectAll') }}
      </button>
    </div>

    <!-- Periods -->
    <div v-if="periods.length > 1" class="flex flex-wrap items-center gap-2">
      <span class="text-[11px] text-zinc-500">{{ t('charts.periodLabel') }}</span>
      <button v-for="p in periods" :key="p.id" @click="pickPeriod(p)"
        class="rounded-full border px-3 py-1 text-xs transition-colors"
        :class="period === p.id
          ? 'border-fuchsia-500 bg-fuchsia-500/15 text-fuchsia-300'
          : 'border-zinc-700 text-zinc-400 hover:border-zinc-500 hover:text-zinc-200'">
        {{ tPeriod(p.id, p.name, platform) }}
      </button>
    </div>

    <!-- Degradation Notice -->
    <div v-if="data?.degraded && data.message"
      class="rounded-lg border border-amber-500/30 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-300">
      ⚠️ {{ data.message }}
    </div>

    <!-- Douyin Notice / Search Breadcrumb -->
    <div v-if="platform === 'douyin' && category.startsWith('custom:')"
      class="flex items-center gap-2 rounded-lg border border-indigo-500/30 bg-indigo-500/10 px-4 py-2.5 text-xs text-indigo-300">
      <span>{{ t('charts.douyinKeywordResult', { kw: category.slice(7) }) }}</span>
      <span class="text-indigo-400/60">{{ t('charts.douyinKeywordHint') }}</span>
      <button @click="backToHot"
        class="ml-auto rounded-full border border-indigo-500/40 px-2.5 py-1 text-[11px] text-indigo-300 hover:border-indigo-400 hover:text-indigo-200">
        {{ t('charts.backToHot') }}
      </button>
    </div>
    <div v-else-if="platform === 'douyin'"
      class="rounded-lg border border-zinc-800 bg-zinc-900/60 px-4 py-2.5 text-[11px] leading-5 text-zinc-500">
      {{ t('charts.douyinTopicNotice1') }}<b class="text-zinc-400">{{ t('charts.douyinTopicNoticeBold') }}</b>{{ t('charts.douyinTopicNotice2') }}
    </div>

    <!-- Grid -->
    <div v-if="loadError" role="alert" class="text-sm text-red-400">
      {{ loadError }} <button class="underline" @click="load(...requested)">{{ t('common.retry') }}</button>
    </div>
    <div v-else-if="loading && !items.length" class="grid grid-cols-2 gap-4 md:grid-cols-3 xl:grid-cols-4">
      <div v-for="i in 8" :key="i" class="h-48 animate-pulse rounded-xl border border-zinc-800 bg-zinc-900/60"></div>
    </div>
    <div v-else-if="!items.length" class="flex flex-col items-center gap-2 py-20 text-zinc-600">
      <span class="text-3xl">📭</span>
      <span class="text-sm">{{ t('charts.emptyChart') }}{{ data?.degraded ? '' : t('charts.emptyRetry') }}</span>
    </div>
    <div v-else class="grid grid-cols-2 gap-4 md:grid-cols-3 xl:grid-cols-4">
      <div v-for="item in items" :key="item.source_id + item.url"
        class="group relative overflow-hidden rounded-xl border transition-all"
        :class="selected[item.url]
          ? 'border-indigo-500 bg-indigo-500/10 shadow-md shadow-indigo-500/10'
          : 'border-zinc-800 bg-zinc-900/60 hover:border-zinc-600'">
        <div class="vh-media-frame relative aspect-video bg-zinc-800">
          <img v-if="item.cover" alt="" :src="item.cover" referrerpolicy="no-referrer" loading="lazy"
            class="h-full w-full object-cover"
            @error="$event.target.style.display = 'none'" />
          <span v-if="item.extra?.rank" class="vh-media-badge absolute left-1.5 top-1.5 rounded bg-black/75 px-1.5 py-0.5 font-mono text-[11px] font-bold"
            :class="item.extra.rank <= 3 ? 'text-amber-400' : 'text-white'">
            #{{ item.extra.rank }}
          </span>
          <!-- Top-right checkbox -->
          <button v-if="item.downloadable" type="button"
            class="absolute right-1.5 top-1.5 z-10 flex h-7 w-7 items-center justify-center rounded-md border transition-colors"
            :class="selected[item.url]
              ? 'border-indigo-400 bg-indigo-500 text-white'
              : 'border-white/60 bg-black/50 text-transparent hover:border-white hover:bg-black/70'"
            :aria-pressed="!!selected[item.url]" :aria-label="`${t('charts.selectVideo')} ${item.title}`"
            :title="selected[item.url] ? t('charts.unselectVideo') : t('charts.selectVideo')"
            @click.stop="toggle(item.url)">
            <svg class="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.5"
              stroke-linecap="round" stroke-linejoin="round"><path d="M5 13l4 4L19 7" /></svg>
          </button>
          <span v-else-if="item.extra?.label"
            class="absolute right-1.5 top-1.5 rounded px-1.5 py-0.5 text-[10px] font-bold"
            :class="LABEL_STYLES[item.extra.label] || 'bg-zinc-600/90 text-white'">
            {{ tBadgeLabel(item.extra.label) }}
          </span>
          <span v-if="item.duration" class="vh-media-badge absolute bottom-1.5 right-1.5 rounded bg-black/75 px-1 py-0.5 font-mono text-[11px] text-white">
            {{ fmtDuration(item.duration) }}
          </span>
          <span v-if="item.downloadable && selected[item.url]"
            class="pointer-events-none absolute inset-0 bg-indigo-500/20">
          </span>
          <span v-if="!item.downloadable"
            class="vh-media-badge absolute bottom-1.5 left-1.5 rounded bg-black/75 px-1 py-0.5 text-[10px] text-white">
            {{ platform === 'douyin' ? t('charts.searchVideosBadge') : t('charts.topicVideosBadge') }}
          </span>
        </div>
        <div class="space-y-1 p-2.5">
          <button type="button" class="line-clamp-2 text-left text-xs font-medium leading-4 text-zinc-200 after:absolute after:inset-0"
            @click="onCardClick(item)">{{ item.title }}</button>
          <div class="flex items-center justify-between gap-2 text-[11px] text-zinc-500">
            <span class="truncate">
              {{ item.author || (item.extra?.video_count ? t('charts.videoCount', { n: item.extra.video_count }) : '') }}
            </span>
            <span class="flex shrink-0 items-center gap-1.5">
              <span v-if="item.likes" :title="t('charts.likesTitle')">❤ {{ fmtCount(item.likes) }}</span>
              <span v-if="item.views" :title="t('charts.viewsTitle')">▶ {{ fmtCount(item.views) }}</span>
            </span>
          </div>
          <div v-if="item.published || item.extra?.source === 'api'"
            class="flex items-center gap-1.5 text-[10px] text-zinc-600">
            <span v-if="item.extra?.source === 'api'"
              class="rounded bg-emerald-500/15 px-1 py-0.5 text-[9px] text-emerald-400">{{ t('charts.officialApi') }}</span>
            <span v-if="item.published">🕒 {{ tPublished(item.published) }}</span>
          </div>
        </div>
      </div>
    </div>

    <DownloadOptionsDialog v-model:show="showOptions" :urls="selectedUrls" :title="t('charts.batchOptionsTitle')"
      @done="onDownloadDone" />
  </div>
</template>
