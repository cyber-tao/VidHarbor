<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useMessage } from 'naive-ui'
import { api } from '../api.js'
import LocalizationSettings from '../components/LocalizationSettings.vue'
import { PLATFORM_OPTIONS, platformLabel } from '../format.js'
import { locale, setLocale, setTheme, t, theme } from '../i18n.js'

const message = useMessage()
const meta = ref(null)
const saving = ref(false)
const dirty = ref(false)
const showKeys = reactive({ evil0ctal: false, yt: false })
const keys = reactive({ evil0ctal: { set: false, clear: false }, yt: { set: false, clear: false } })
const localization = ref(null)
const localizationKeys = ref({})
const invalidLocalizationField = ref('')
const localizationDefaults = {
  llm_provider: 'auto', asr_provider: 'auto', tts_provider: 'auto',
  openai_base_url: 'https://api.openai.com/v1',
  openai_llm_protocol: 'responses', openai_llm_model: '', openai_asr_model: '',
  openai_tts_model: '', openai_voice: '',
  openai_interpret_protocol: 'realtime_translate', openai_interpret_model: 'gpt-realtime-translate',
  openai_chat_audio_model: 'gpt-audio-1.5',
  volc_llm_model: 'ark-code-latest', volc_llm_protocol: 'chat_completions', volc_llm_temperature: null,
  volc_voice_match_model: 'doubao-seed-2.1-lite',
  volc_vision_model: 'doubao-seed-2.1-lite',
  enable_visual_speaker_analysis: true,
  volc_asr_model: 'doubao-seed-asr-2.0', volc_asr_punctuation: true,
  volc_asr_normalize_numbers: true, volc_asr_smooth: false,
  volc_tts_model: 'doubao-seed-tts-2.0', volc_voice: '',
  volc_tts_speed: 1, volc_tts_pitch: 0, volc_tts_volume: 1,
}
const localizationSecrets = ['openai_api_key', 'volc_plan_api_key']
let saved = null
const loading = ref(true)
const loadError = ref('')
const cookieError = ref('')
let disposed = false

const form = reactive({
  max_height: 1080, sub_langs: 'zh.*, en.*', audio_langs: '',
  proxy: '', proxyPlatforms: [],
  concurrency: 2, per_platform: 2, transcode: 1,
  video_codec: 'h265', hw_encoder: 'auto',
  evil0ctal_enabled: true, evil0ctal_base_url: '', evil0ctal_api_key: '',
  yt_api_key: '', yt_region: 'US',
  timezone: 'Asia/Shanghai',
  upload_concurrency: 1,
  upload_per_platform: 1,
  upload_default_visibility: 'private',
  enable_youtube_scheduling: false,
  enable_douyin_scheduling: false,
  upload_browser_headless: true,
  upload_browser_channel: 'auto',
  upload_burn_in_font_size: 22,
  upload_burn_in_margin_v: 28,
  upload_bili_copyright: 2,
  upload_bili_line: 'auto',
  upload_bili_chunk_mb: 5,
  upload_prompt_hint: '',
})

const heights = computed(() => [
  { v: 0, label: t('optionsDialog.bestUnlimited') },
  { v: 2160, label: '2160p 4K' },
  { v: 1440, label: '1440p 2K' },
  { v: 1080, label: t('settings.heightRecommended') },
  { v: 720, label: '720p' },
  { v: 480, label: '480p' },
  { v: 360, label: '360p' },
])

function splitList(text) {
  return text.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
}

function parseVoiceOverrides(text) {
  const voices = new Map()
  for (const line of text.split(/\r?\n/)) {
    if (!line.trim()) continue
    const entry = line.split('=')
    const language = entry[0].trim().toLowerCase().replaceAll('_', '-')
    const voice = entry[1]?.trim()
    if (entry.length !== 2 || !/^[a-z]{2,8}(?:-[a-z0-9]{1,8})*$/.test(language) || !voice || voices.has(language)) {
      return null
    }
    voices.set(language, voice)
  }
  return Object.fromEntries([...voices].sort(([left], [right]) => left.localeCompare(right)))
}

function toPayload() {
  const data = {
    download: {
      max_height: Number(form.max_height),
      concurrency: Number(form.concurrency),
      per_platform_concurrency: Number(form.per_platform),
      sub_langs: splitList(form.sub_langs),
      audio_langs: splitList(form.audio_langs),
      proxy: form.proxy.trim(),
      proxy_platforms: [...form.proxyPlatforms],
    },
    library: { video_codec: form.video_codec, hw_encoder: form.hw_encoder, transcode_concurrency: Number(form.transcode) },
    evil0ctal: { enabled: form.evil0ctal_enabled, base_url: form.evil0ctal_base_url.trim() },
    youtube: { region_code: (form.yt_region || 'US').trim().toUpperCase() },
    scheduler: { timezone: form.timezone.trim() },
    upload: {
      concurrency: Number(form.upload_concurrency),
      per_platform_concurrency: Number(form.upload_per_platform),
      default_visibility: form.upload_default_visibility,
      enable_youtube_scheduling: form.enable_youtube_scheduling,
      enable_douyin_scheduling: form.enable_douyin_scheduling,
      browser_headless: form.upload_browser_headless,
      browser_channel: form.upload_browser_channel,
      burn_in_font_size: Number(form.upload_burn_in_font_size),
      burn_in_margin_v: Number(form.upload_burn_in_margin_v),
      bilibili_default_copyright: Number(form.upload_bili_copyright),
      bilibili_line: form.upload_bili_line,
      bilibili_chunk_size_mb: Number(form.upload_bili_chunk_mb),
      metadata_prompt_hint: form.upload_prompt_hint.trim(),
    },
  }
  if (localization.value) {
    const settings = localization.value
    data.localization = Object.fromEntries(Object.keys(localizationDefaults).map((field) => {
      const value = settings[field]
      return [field, typeof value === 'string' ? value.trim() : value]
    }))
    data.localization.volc_voices = parseVoiceOverrides(settings.volc_voices_text)
  }
  return data
}

function changedFields(current, original) {
  const patch = {}
  for (const [section, fields] of Object.entries(current)) {
    for (const [key, value] of Object.entries(fields)) {
      if (JSON.stringify(value) !== JSON.stringify(original[section][key])) {
        (patch[section] ??= {})[key] = value
      }
    }
  }
  return patch
}

function keyPlaceholder(k, example) {
  if (k.clear) return t('settings.keyClearOnSave')
  return k.set ? t('settings.keyAlreadySet') : example
}

function clearKey(which) {
  keys[which].clear = true
  if (which === 'evil0ctal') form.evil0ctal_api_key = ''
  else form.yt_api_key = ''
  dirty.value = true
}

function loadLocalization(settings) {
  if (!settings) {
    localization.value = null
    return
  }
  localization.value = Object.fromEntries(Object.entries(localizationDefaults).map(([field, fallback]) =>
    [field, settings[field] ?? fallback]))
  localization.value.volc_voices_text = Object.entries(settings.volc_voices || {})
    .map(([language, voice]) => `${language}=${voice}`).join('\n')
  localizationKeys.value = Object.fromEntries(localizationSecrets.map((key) => {
    localization.value[key] = ''
    return [key, { set: settings[`${key}_set`] === true, clear: false }]
  }))
  invalidLocalizationField.value = ''
}

function editLocalization(field) {
  dirty.value = true
  if (invalidLocalizationField.value === field) invalidLocalizationField.value = ''
  if (localizationKeys.value[field]) localizationKeys.value[field].clear = false
}

function toggleLocalizationKey(key) {
  localization.value[key] = ''
  localizationKeys.value[key].clear = !localizationKeys.value[key].clear
  dirty.value = true
}

async function load(res = null) {
  loading.value = true
  loadError.value = ''
  try {
    res ??= await api.getSettings()
    meta.value = res.meta
    const d = res.settings
    form.max_height = d.download.max_height
    form.sub_langs = d.download.sub_langs.join(', ')
    form.audio_langs = d.download.audio_langs.join(', ')
    form.concurrency = d.download.concurrency ?? 2
    form.per_platform = d.download.per_platform_concurrency ?? 2
    form.proxy = d.download.proxy || ''
    form.proxyPlatforms = d.download.proxy_platforms || []
    form.transcode = d.library.transcode_concurrency ?? 1
    form.video_codec = d.library.video_codec
    form.hw_encoder = d.library.hw_encoder
    form.evil0ctal_enabled = d.evil0ctal.enabled
    form.evil0ctal_base_url = d.evil0ctal.base_url
    form.evil0ctal_api_key = ''
    form.yt_api_key = ''
    keys.evil0ctal = { set: d.evil0ctal.api_key_set, clear: false }
    keys.yt = { set: d.youtube.api_key_set, clear: false }
    form.yt_region = d.youtube.region_code
    form.timezone = d.scheduler.timezone
    const u = d.upload || {}
    form.upload_concurrency = u.concurrency ?? 1
    form.upload_per_platform = u.per_platform_concurrency ?? 1
    form.upload_default_visibility = u.default_visibility ?? 'private'
    form.enable_youtube_scheduling = u.enable_youtube_scheduling ?? false
    form.enable_douyin_scheduling = u.enable_douyin_scheduling ?? false
    form.upload_browser_headless = u.browser_headless ?? true
    form.upload_browser_channel = u.browser_channel ?? 'auto'
    form.upload_burn_in_font_size = u.burn_in_font_size ?? 22
    form.upload_burn_in_margin_v = u.burn_in_margin_v ?? 28
    form.upload_bili_copyright = u.bilibili_default_copyright ?? 2
    form.upload_bili_line = u.bilibili_line ?? 'auto'
    form.upload_bili_chunk_mb = u.bilibili_chunk_size_mb ?? 5
    form.upload_prompt_hint = u.metadata_prompt_hint ?? ''
    loadLocalization(d.localization)
    saved = toPayload()
    dirty.value = false
  } catch (e) {
    loadError.value = e.message
  } finally {
    loading.value = false
  }
}
onMounted(() => { load(); loadCookies() })

async function save() {
  if (!saved || saving.value) return
  const current = toPayload()
  const temperature = current.localization?.volc_llm_temperature
  if (temperature != null && !(temperature >= 0 && temperature <= 2)) {
    invalidLocalizationField.value = 'volc_llm_temperature'
    return
  }
  if (current.localization?.volc_voices === null) {
    invalidLocalizationField.value = 'volc_voices_text'
    return
  }
  const patch = changedFields(current, saved)
  const evilKey = form.evil0ctal_api_key.trim()
  if (evilKey || keys.evil0ctal.clear) (patch.evil0ctal ??= {}).api_key = evilKey
  const ytKey = form.yt_api_key.trim()
  if (ytKey || keys.yt.clear) (patch.youtube ??= {}).api_key = ytKey
  if (localization.value) {
    for (const key of localizationSecrets) {
      const replacement = localization.value[key].trim()
      if (replacement || localizationKeys.value[key].clear) (patch.localization ??= {})[key] = replacement
    }
  }
  if (!Object.keys(patch).length) {
    dirty.value = false
    return
  }
  saving.value = true
  try {
    const res = await api.putSettings(patch)
    await load({ settings: res.settings, meta: meta.value })
    message.success(t('settings.savedMsg'))
  } catch (e) {
    message.error(e.message)
  } finally {
    saving.value = false
  }
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text)
    message.success(t('settings.copiedMsg'))
  } catch {
    message.error(t('settings.copyFailed'))
  }
}

// ---- Login Management ----
const cookies = ref({})
const browsers = ref(['chrome', 'edge', 'firefox'])
const importBusy = ref('')
const checkBusy = ref('')
const uploadReadiness = reactive({})
const browserSel = reactive({})
const loginUrls = {
  bilibili: 'https://passport.bilibili.com/login',
  youtube: 'https://accounts.google.com/',
  tiktok: 'https://www.tiktok.com/login',
  douyin: 'https://www.douyin.com/',
}

async function loadCookies() {
  try {
    const res = await api.cookiesStatus()
    cookieError.value = ''
    cookies.value = res.platforms
    browsers.value = res.browsers
    for (const pid of Object.keys(res.platforms)) {
      if (!browserSel[pid]) browserSel[pid] = 'chrome'
    }
  } catch (e) { cookieError.value = e.message }
}

function onUpload(platform, ev) {
  const file = ev.target.files?.[0]
  if (!file) return
  api.uploadCookies(platform, file)
    .then((r) => {
      const suffix = r.nickname ? ` (${r.nickname})` : ''
      message.success(t('settings.uploadedCookiesMsg', { n: r.count }) + suffix)
      loadCookies()
    })
    .catch((e) => message.error(e.message))
  ev.target.value = ''
}

async function importBrowser(platform, browser) {
  importBusy.value = platform + browser
  try {
    const r = await api.importCookies(platform, browser)
    const suffix = r.nickname ? ` (${r.nickname})` : ''
    message.success(t('settings.importedBrowserMsg', { b: browser, n: r.count }) + suffix)
    loadCookies()
  } catch (e) {
    message.error(e.message)
  } finally {
    importBusy.value = ''
  }
}

async function removeCookies(platform) {
  try {
    await api.deleteCookies(platform)
    delete uploadReadiness[platform]
    message.success(t('settings.clearedMsg'))
    loadCookies()
  } catch (e) { message.error(e.message) }
}

async function checkUploadLogin(platform) {
  checkBusy.value = platform
  try {
    const res = await api.checkUploadPlatform(platform)
    uploadReadiness[platform] = res.readiness
    if (res.readiness?.ready) {
      message.success(res.readiness.live_message || t('settings.configured'))
    } else {
      message.warning(res.readiness?.live_message || (res.readiness?.issues || []).join('；'))
    }
    loadCookies()
  } catch (e) {
    message.error(e.message)
  } finally {
    checkBusy.value = ''
  }
}

// Bilibili QR
const qr = reactive({ show: false, dataUrl: '', key: '', status: '', nickname: '' })
let pollTimer = null

async function startQR() {
  try {
    const r = await api.createBiliQR()
    qr.show = true
    qr.dataUrl = r.qr_data_url
    qr.key = r.qrcode_key
    qr.status = 'waiting'
    poll()
  } catch (e) {
    message.error(e.message)
  }
}

function poll() {
  if (disposed || !qr.show) return
  clearTimeout(pollTimer)
  pollTimer = setTimeout(async () => {
    if (!qr.show || !qr.key) return
    try {
      const r = await api.pollBiliQR(qr.key)
      qr.status = r.status
      if (r.status === 'success') {
        qr.nickname = r.nickname || ''
        message.success(`${t('settings.biliLoginSuccess')}${r.nickname ? ': ' + r.nickname : ''}`)
        loadCookies()
        setTimeout(() => { qr.show = false }, 1200)
        return
      }
      if (r.status === 'expired') return
    } catch { /* continue polling */ }
    poll()
  }, 2000)
}

function closeQR() {
  qr.show = false
  qr.key = ''
  clearTimeout(pollTimer)
}

// Persistent Browser Login (in-page interactive viewport for Douyin / YouTube / TikTok)
const browserLoginState = reactive({})
const browserLoginTimers = new Map()
const browserModal = reactive({
  show: false,
  platform: '',
  stage: 'loading',
  qrDataUrl: '',
  nickname: '',
  message: '',
  inputText: '',
  clickDot: null,
})
let dragStart = null
let clickDotTimer = null

function clearBrowserLoginTimer(platform) {
  const timer = browserLoginTimers.get(platform)
  if (timer) {
    clearTimeout(timer)
    browserLoginTimers.delete(platform)
  }
}

function showClickMarker(nx, ny) {
  clearTimeout(clickDotTimer)
  browserModal.clickDot = { x: nx * 100, y: ny * 100 }
  clickDotTimer = setTimeout(() => {
    browserModal.clickDot = null
  }, 650)
}

async function startBrowserLogin(platform) {
  try {
    const res = await api.startBrowserLogin(platform)
    if (res.status === 'success') {
      browserLoginState[platform] = 'idle'
      if (browserModal.platform === platform) browserModal.show = false
      message.success(res.nickname ? `${t('settings.browserLoginSuccess')}: ${res.nickname}` : t('settings.browserLoginSuccess'))
      loadCookies()
      return
    }
    browserLoginState[platform] = 'running'
    if (res.mode === 'interactive' || res.mode === 'qr') {
      browserModal.show = true
      browserModal.platform = platform
      browserModal.stage = res.stage || 'loading'
      browserModal.qrDataUrl = res.qr_data_url || ''
      browserModal.nickname = ''
      browserModal.message = res.message || ''
      browserModal.inputText = ''
      browserModal.clickDot = null
    } else {
      message.info(t('settings.browserLoginOpened'))
    }
    scheduleBrowserLoginPoll(platform, 600)
  } catch (e) {
    browserLoginState[platform] = 'idle'
    message.error(e.message)
  }
}

function scheduleBrowserLoginPoll(platform, delayMs = 1000) {
  if (disposed) return
  clearBrowserLoginTimer(platform)
  const timer = setTimeout(async () => {
    if (browserLoginState[platform] !== 'running') return
    try {
      const r = await api.pollBrowserLogin(platform)
      if (r.status === 'running') {
        if ((r.mode === 'interactive' || r.mode === 'qr') && browserModal.show && browserModal.platform === platform) {
          browserModal.stage = r.stage || browserModal.stage
          browserModal.message = r.message || ''
          if (r.qr_data_url) browserModal.qrDataUrl = r.qr_data_url
        }
      } else if (r.status === 'success') {
        browserLoginState[platform] = 'idle'
        clearBrowserLoginTimer(platform)
        if (browserModal.show && browserModal.platform === platform) {
          browserModal.stage = 'success'
          browserModal.nickname = r.nickname || ''
          browserModal.message = r.message || ''
          setTimeout(() => {
            if (browserModal.platform === platform) browserModal.show = false
          }, 1200)
        }
        message.success(r.nickname ? `${t('settings.browserLoginSuccess')}: ${r.nickname}` : t('settings.browserLoginSuccess'))
        loadCookies()
        return
      } else if (r.status === 'canceled') {
        browserLoginState[platform] = 'idle'
        clearBrowserLoginTimer(platform)
        if (browserModal.show && browserModal.platform === platform) browserModal.show = false
        message.info(r.message || t('settings.browserLoginCanceled'))
        return
      } else if (r.status === 'expired') {
        browserLoginState[platform] = 'idle'
        clearBrowserLoginTimer(platform)
        if (browserModal.show && browserModal.platform === platform) {
          browserModal.stage = 'qr_expired'
          browserModal.message = r.message || t('settings.browserLoginExpired')
        }
        message.warning(r.message || t('settings.browserLoginExpired'))
        return
      } else if (r.status === 'error') {
        browserLoginState[platform] = 'idle'
        clearBrowserLoginTimer(platform)
        if (browserModal.show && browserModal.platform === platform) {
          browserModal.stage = 'error'
          browserModal.message = r.message || 'Browser login failed'
        }
        message.error(r.message || 'Browser login failed')
        return
      }
    } catch { /* continue polling */ }
    if (browserLoginState[platform] === 'running') {
      scheduleBrowserLoginPoll(platform, 1000)
    }
  }, delayMs)
  browserLoginTimers.set(platform, timer)
}

async function dispatchBrowserAction(payload) {
  const platform = browserModal.platform
  if (!platform || browserLoginState[platform] !== 'running') return
  try {
    await api.sendBrowserLoginAction(platform, payload)
    scheduleBrowserLoginPoll(platform, 450)
  } catch (e) {
    message.error(e.message)
  }
}

function normalizedPoint(ev) {
  const el = ev.currentTarget
  if (!el) return null
  const rect = el.getBoundingClientRect()
  if (rect.width <= 0 || rect.height <= 0) return null
  return {
    nx: Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width)),
    ny: Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height)),
    px: ev.clientX,
    py: ev.clientY,
  }
}

function onViewportPointerDown(ev) {
  if (!browserModal.qrDataUrl || browserLoginState[browserModal.platform] !== 'running') return
  if (ev.button !== 0) return
  dragStart = normalizedPoint(ev)
}

async function onViewportPointerUp(ev) {
  const start = dragStart
  dragStart = null
  if (!start || !browserModal.qrDataUrl || browserLoginState[browserModal.platform] !== 'running') return
  const end = normalizedPoint(ev)
  if (!end) return
  const moved = Math.hypot(end.px - start.px, end.py - start.py)
  showClickMarker(end.nx, end.ny)
  if (moved >= 8) {
    await dispatchBrowserAction({ action: 'drag', x: start.nx, y: start.ny, x2: end.nx, y2: end.ny })
  } else {
    await dispatchBrowserAction({ action: 'click', x: end.nx, y: end.ny })
  }
}

async function onViewportWheel(ev) {
  if (!browserModal.qrDataUrl || browserLoginState[browserModal.platform] !== 'running') return
  const deltaY = Math.max(-1200, Math.min(1200, Math.round(ev.deltaY || 0)))
  if (deltaY !== 0) {
    await dispatchBrowserAction({ action: 'scroll', delta_y: deltaY })
  }
}

async function sendModalText(submit = false) {
  const text = browserModal.inputText
  if (!text) return
  browserModal.inputText = ''
  await dispatchBrowserAction({ action: 'text', text, submit })
}

async function refreshBrowserQr() {
  const platform = browserModal.platform
  if (!platform) return
  browserModal.stage = 'loading'
  browserModal.qrDataUrl = ''
  if (browserLoginState[platform] === 'running') {
    try {
      await api.refreshBrowserLogin(platform)
      scheduleBrowserLoginPoll(platform, 600)
    } catch (e) {
      message.error(e.message)
    }
  } else {
    await startBrowserLogin(platform)
  }
}

async function stopBrowserLogin(platform) {
  clearBrowserLoginTimer(platform)
  browserLoginState[platform] = 'idle'
  try {
    await api.cancelBrowserLogin(platform)
    message.info(t('settings.browserLoginCanceled'))
  } catch (e) {
    message.error(e.message)
  }
}

async function closeBrowserModal() {
  const platform = browserModal.platform
  browserModal.show = false
  browserModal.qrDataUrl = ''
  browserModal.inputText = ''
  browserModal.clickDot = null
  dragStart = null
  if (platform && browserLoginState[platform] === 'running') {
    await stopBrowserLogin(platform)
  }
}

onBeforeUnmount(() => {
  disposed = true
  clearTimeout(pollTimer)
  clearTimeout(clickDotTimer)
  for (const timer of browserLoginTimers.values()) {
    clearTimeout(timer)
  }
  browserLoginTimers.clear()
})
</script>

<template>
  <div class="mx-auto w-full min-w-0 max-w-4xl space-y-5 p-3 sm:p-6">
    <div class="flex items-center gap-3">
      <h1 class="text-xl font-semibold">{{ t('settings.title') }}</h1>
      <button :disabled="loading || !!loadError || saving || !dirty" @click="save"
        class="ml-auto rounded-lg bg-indigo-500 px-4 py-1.5 text-xs font-medium text-white hover:bg-indigo-400 disabled:opacity-40">
        {{ saving ? t('settings.saving') : t('settings.saveBtn') }}
      </button>
    </div>

    <p v-if="loading" role="status">{{ t('common.loading') }}</p>
    <p v-else-if="loadError" role="alert" class="text-sm text-red-400">
      {{ loadError }} <button class="underline" @click="load()">{{ t('common.retry') }}</button>
    </p>
    <fieldset v-else :disabled="saving" class="min-w-0 space-y-5 border-0 p-0">
    <!-- Appearance & Language -->
    <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-5">
      <div class="mb-3 text-sm font-medium text-zinc-200">{{ t('settings.appearanceTitle') }}</div>
      <div class="grid gap-4 sm:grid-cols-2">
        <div class="space-y-1.5">
          <span class="block text-xs text-zinc-400">{{ t('settings.languageLabel') }}</span>
          <div class="inline-flex gap-1 rounded-lg border border-zinc-800 bg-zinc-950 p-1 text-xs">
            <button type="button" @click="setLocale('en')"
              class="rounded-md px-3 py-1 font-medium transition-colors"
              :class="locale === 'en' ? 'bg-indigo-500 text-white' : 'text-zinc-400 hover:text-zinc-200'">
              English
            </button>
            <button type="button" @click="setLocale('zh')"
              class="rounded-md px-3 py-1 font-medium transition-colors"
              :class="locale === 'zh' ? 'bg-indigo-500 text-white' : 'text-zinc-400 hover:text-zinc-200'">
              简体中文
            </button>
          </div>
        </div>
        <div class="space-y-1.5">
          <span class="block text-xs text-zinc-400">{{ t('settings.themeLabel') }}</span>
          <div class="inline-flex gap-1 rounded-lg border border-zinc-800 bg-zinc-950 p-1 text-xs">
            <button type="button" @click="setTheme('dark')"
              class="rounded-md px-3 py-1 font-medium transition-colors"
              :class="theme === 'dark' ? 'bg-indigo-500 text-white' : 'text-zinc-400 hover:text-zinc-200'">
              {{ t('settings.themeDark') }}
            </button>
            <button type="button" @click="setTheme('light')"
              class="rounded-md px-3 py-1 font-medium transition-colors"
              :class="theme === 'light' ? 'bg-indigo-500 text-white' : 'text-zinc-400 hover:text-zinc-200'">
              {{ t('settings.themeLight') }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Default Download Options -->
    <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-5">
      <div class="mb-3 text-sm font-medium text-zinc-200">{{ t('settings.downloadTitle') }}</div>
      <div class="grid gap-4 sm:grid-cols-3">
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.maxHeight') }}</span>
          <select v-model.number="form.max_height" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option v-for="h in heights" :key="h.v" :value="h.v">{{ h.label }}</option>
          </select>
        </label>
        <label class="space-y-1.5 sm:col-span-2">
          <span class="text-xs text-zinc-400">{{ t('settings.subLangs') }}</span>
          <input v-model="form.sub_langs" @input="dirty = true" placeholder="zh.*, en.*"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-indigo-500" />
        </label>
        <label class="space-y-1.5 sm:col-span-2">
          <span class="text-xs text-zinc-400">{{ t('settings.audioLangs') }}</span>
          <input v-model="form.audio_langs" @input="dirty = true" placeholder="zh, ja, en"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-indigo-500" />
        </label>
        <label class="space-y-1.5 sm:col-span-3">
          <span class="text-xs text-zinc-400">{{ t('settings.proxyLabel') }}</span>
          <input v-model="form.proxy" @input="dirty = true" placeholder="http://host.docker.internal:7890"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-indigo-500" />
        </label>
        <div class="space-y-1.5 sm:col-span-3">
          <span class="text-xs text-zinc-400">{{ t('settings.proxyPlatforms') }}</span>
          <div class="flex flex-wrap gap-4">
            <label v-for="pf in PLATFORM_OPTIONS" :key="pf.id" class="flex items-center gap-1.5 text-xs text-zinc-300">
              <input type="checkbox" :value="pf.id" v-model="form.proxyPlatforms" @change="dirty = true"
                class="size-3.5 accent-indigo-500" />
              {{ pf.label }}
            </label>
          </div>
        </div>
      </div>
    </div>

    <!-- Concurrency & Performance -->
    <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-5">
      <div class="mb-3 text-sm font-medium text-zinc-200">{{ t('settings.concurrencyTitle') }}</div>
      <div class="grid gap-4 sm:grid-cols-3">
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.globalDownloadConcurrency') }}</span>
          <select v-model.number="form.concurrency" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option v-for="n in 8" :key="n" :value="n">{{ t('settings.nConcurrentDownloads', { n }) }}</option>
          </select>
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.perPlatformConcurrency') }}</span>
          <select v-model.number="form.per_platform" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option v-for="n in 8" :key="n" :value="n">{{ t('settings.nConcurrentDownloads', { n }) }}</option>
          </select>
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.globalTranscodeConcurrency') }}</span>
          <select v-model.number="form.transcode" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option v-for="n in 8" :key="n" :value="n">{{ t('settings.nConcurrentTranscodes', { n }) }}</option>
          </select>
        </label>
      </div>
      <div class="mt-3 rounded-lg bg-zinc-950/60 px-3 py-2 text-[11px] leading-4 text-zinc-500">
        {{ t('settings.concurrencyNote') }}
      </div>
    </div>

    <!-- Video Encoding -->
    <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-5">
      <div class="mb-3 text-sm font-medium text-zinc-200">{{ t('settings.encodingTitle') }}</div>
      <div class="grid gap-4 sm:grid-cols-2">
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.targetCodec') }}</span>
          <select v-model="form.video_codec" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option value="h265">{{ t('settings.codecH265Default') }}</option>
            <option value="h264">{{ t('settings.codecH264Compat') }}</option>
          </select>
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.hevcEncoder') }}</span>
          <select v-model="form.hw_encoder" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option value="auto">{{ t('settings.encoderAuto') }}</option>
            <option v-for="e in (meta?.encoders ?? []).filter((x) => x !== 'auto')" :key="e" :value="e">{{ e }}</option>
          </select>
        </label>
      </div>
      <div class="mt-3 rounded-lg bg-zinc-950/60 px-3 py-2 text-[11px] text-zinc-500">
        {{ t('settings.detectedEncoderPrefix') }}<span class="font-mono text-zinc-300">{{ meta?.hevc_encoder || '…' }}</span>
        {{ t('settings.detectedEncoderNote') }}
      </div>
    </div>

    <!-- Login Management (Cookies) -->
    <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-5">
      <div class="mb-1 text-sm font-medium text-zinc-200">{{ t('settings.cookiesTitle') }}</div>
      <div class="mb-3 text-[11px] text-zinc-500">
        {{ t('settings.cookiesNote') }}
      </div>
      <p v-if="cookieError" role="alert" class="text-sm text-red-400">
        {{ cookieError }} <button class="underline" @click="loadCookies">{{ t('common.retry') }}</button>
      </p>
      <div class="grid gap-3 sm:grid-cols-2">
        <div v-for="(p, pid) in cookies" :key="pid"
          class="rounded-lg border border-zinc-800 bg-zinc-950/40 p-3">
          <div class="flex items-center gap-2">
            <span class="text-xs font-medium text-zinc-200">{{ platformLabel(pid) }}</span>
            <span v-if="p.exists || p.browser_profile" class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] text-emerald-400">
              {{ t('settings.configured') }}{{ p.nickname ? ` · ${p.nickname}` : '' }}
            </span>
            <span v-else class="rounded-full bg-zinc-800 px-2 py-0.5 text-[10px] text-zinc-500">{{ t('settings.notConfigured') }}</span>
            <span v-if="p.browser_profile" class="rounded-full bg-indigo-500/15 px-2 py-0.5 text-[10px] text-indigo-300">
              {{ t('settings.browserProfileSaved') }}
            </span>
          </div>
          <div v-if="p.exists" class="mt-1 text-[10px] text-zinc-600">{{ t('settings.updatedAt', { t: p.updated_at }) }}</div>
          <div class="mt-2.5 flex flex-wrap items-center gap-1.5">
            <button v-if="pid === 'bilibili'" @click="startQR"
              class="rounded border border-indigo-500/50 bg-indigo-500/10 px-2.5 py-1 text-[11px] text-indigo-300 hover:bg-indigo-500/20">{{ t('settings.qrLoginBtn') }}</button>
            <template v-if="p.browser_login_supported">
              <button v-if="browserLoginState[pid] !== 'running'" @click="startBrowserLogin(pid)"
                class="rounded border border-indigo-500/50 bg-indigo-500/10 px-2.5 py-1 text-[11px] text-indigo-300 hover:bg-indigo-500/20">
                {{ pid === 'douyin' ? t('settings.douyinQrBtn') : t('settings.browserLoginBtn') }}
              </button>
              <template v-else>
                <button disabled class="rounded border border-indigo-500/40 bg-indigo-500/10 px-2.5 py-1 text-[11px] text-indigo-300 opacity-75">
                  {{ t('settings.browserLoginWaiting') }}
                </button>
                <button @click="stopBrowserLogin(pid)"
                  class="rounded border border-zinc-700 px-2.5 py-1 text-[11px] text-zinc-300 hover:border-red-500/60 hover:text-red-300">
                  {{ t('settings.browserLoginCancel') }}
                </button>
              </template>
            </template>
            <a :href="loginUrls[pid]" target="_blank"
              class="rounded border border-zinc-700 px-2.5 py-1 text-[11px] text-zinc-300 hover:border-zinc-500">{{ t('settings.openLoginPage') }}</a>
            <span v-if="p.browser_profile" class="text-[11px] text-zinc-400">{{ t('common.profileHint') }}</span>
            <label v-else class="cursor-pointer rounded border border-zinc-700 has-[:focus-visible]:ring-2 px-2.5 py-1 text-[11px] text-zinc-300 hover:border-zinc-500">
              {{ t('settings.uploadCookies') }}
              <input type="file" accept=".txt" class="sr-only" @change="onUpload(pid, $event)" />
            </label>
            <select v-if="!p.browser_profile" v-model="browserSel[pid]" :aria-label="t('settings.importFromBrowser')"
              class="rounded border border-zinc-700 bg-zinc-950 px-1.5 py-1 text-[11px] text-zinc-300 outline-none focus:border-indigo-500">
              <option v-for="b in browsers" :key="b" :value="b">{{ b }}</option>
            </select>
            <button v-if="!p.browser_profile" @click="importBrowser(pid, browserSel[pid] || 'chrome')"
              :disabled="!!importBusy"
              class="rounded border border-zinc-700 px-2.5 py-1 text-[11px] text-zinc-300 hover:border-emerald-500/60 hover:text-emerald-300 disabled:opacity-40">
              {{ importBusy === pid + (browserSel[pid] || 'chrome') ? t('settings.importingBtn') : t('settings.importFromBrowser') }}
            </button>
            <button v-if="p.exists || p.browser_profile" @click="checkUploadLogin(pid)" :disabled="checkBusy === pid"
              class="rounded border border-zinc-700 px-2.5 py-1 text-[11px] text-zinc-300 hover:border-indigo-500/60 hover:text-indigo-300 disabled:opacity-40">
              {{ checkBusy === pid ? t('settings.checkingLogin') : t('settings.checkUploadLogin') }}
            </button>
            <button v-if="p.exists || p.browser_profile" @click="removeCookies(pid)"
              class="rounded border border-zinc-700 px-2.5 py-1 text-[11px] text-zinc-500 hover:border-red-500/60 hover:text-red-300">{{ t('settings.clearBtn') }}</button>
          </div>
          <div v-if="uploadReadiness[pid]" class="mt-1.5 text-[10px]"
            :class="uploadReadiness[pid].ready ? 'text-emerald-400' : 'text-amber-300'">
            {{ uploadReadiness[pid].live_message || (uploadReadiness[pid].issues || []).join('；') }}
          </div>
        </div>
      </div>
    </div>

    <!-- Platform Upload & Monitor Settings -->
    <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-5">
      <div class="mb-3 text-sm font-medium text-zinc-200">{{ t('settings.uploadTitle') }}</div>
      <div class="grid gap-4 sm:grid-cols-3">
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.uploadConcurrency') }}</span>
          <select v-model.number="form.upload_concurrency" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option v-for="n in 4" :key="n" :value="n">{{ n }}</option>
          </select>
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.uploadPerPlatformConcurrency') }}</span>
          <select v-model.number="form.upload_per_platform" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option v-for="n in 2" :key="n" :value="n">{{ n }}</option>
          </select>
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.uploadDefaultVisibility') }}</span>
          <select v-model="form.upload_default_visibility" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option value="private">{{ t('uploads.visibilities.private') }}</option>
            <option value="draft">{{ t('uploads.visibilities.draft') }}</option>
            <option value="unlisted">{{ t('uploads.visibilities.unlisted') }}</option>
            <option value="public">{{ t('uploads.visibilities.public') }}</option>
          </select>
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.uploadBrowserChannel') }}</span>
          <select v-model="form.upload_browser_channel" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option value="auto">auto</option>
            <option value="chromium">chromium</option>
            <option value="chrome">chrome</option>
            <option value="msedge">msedge</option>
          </select>
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.uploadBurnInFontSize') }}</span>
          <input v-model.number="form.upload_burn_in_font_size" type="number" min="12" max="48" @input="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 outline-none focus:border-indigo-500" />
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.uploadBurnInMarginV') }}</span>
          <input v-model.number="form.upload_burn_in_margin_v" type="number" min="8" max="120" @input="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 outline-none focus:border-indigo-500" />
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.uploadBiliCopyright') }}</span>
          <select v-model.number="form.upload_bili_copyright" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option :value="2">{{ t('settings.uploadBiliCopyrightRepost') }}</option>
            <option :value="1">{{ t('settings.uploadBiliCopyrightOriginal') }}</option>
          </select>
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.uploadBiliLine') }}</span>
          <select v-model="form.upload_bili_line" @change="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-indigo-500">
            <option value="auto">auto</option>
            <option value="bda2">bda2 (百度)</option>
            <option value="ws">ws (网宿)</option>
            <option value="qn">qn (七牛)</option>
            <option value="tx">tx (腾讯)</option>
            <option value="txa">txa (腾讯海外)</option>
          </select>
        </label>
        <label class="space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.uploadBiliChunkMb') }}</span>
          <input v-model.number="form.upload_bili_chunk_mb" type="number" min="2" max="10" @input="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 outline-none focus:border-indigo-500" />
        </label>
        <label class="flex items-center gap-2 text-xs text-zinc-300 sm:col-span-3">
          <input type="checkbox" v-model="form.upload_browser_headless" @change="dirty = true" class="accent-indigo-500" />
          {{ t('settings.uploadBrowserHeadless') }}
        </label>
        <label class="space-y-1.5 sm:col-span-3">
          <span class="text-xs text-zinc-400">{{ t('settings.uploadPromptHint') }}</span>
          <input v-model="form.upload_prompt_hint" @input="dirty = true" :placeholder="t('settings.uploadPromptHintPlaceholder')"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-indigo-500" />
        </label>
      </div>
      <div class="mt-3 space-y-2 text-xs text-zinc-400">
        <p>{{ t('uploads.enableScheduling') }}</p>
        <div class="flex flex-wrap gap-4">
          <label v-for="platform in ['youtube', 'douyin']" :key="platform" class="flex items-center gap-2">
            <input type="checkbox" v-model="form['enable_' + platform + '_scheduling']" @change="dirty = true" class="accent-indigo-500" />
            {{ platformLabel(platform) }} · {{ t('uploads.visibilities.scheduled') }}
          </label>
        </div>
      </div>
    </div>

    <!-- Evil0ctal Fallback & YouTube API & System -->
    <div class="grid gap-4 sm:grid-cols-2">
      <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-5">
        <div class="mb-3 text-sm font-medium text-zinc-200">{{ t('settings.evil0ctalTitle') }}</div>
        <label class="flex items-center gap-2 text-xs text-zinc-300">
          <input type="checkbox" v-model="form.evil0ctal_enabled" @change="dirty = true" class="accent-indigo-500" />
          {{ t('settings.evil0ctalEnable') }}
        </label>
        <label class="mt-3 block space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.serviceUrl') }}</span>
          <input v-model="form.evil0ctal_base_url" @input="dirty = true" placeholder="http://127.0.0.1:8000"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-indigo-500" />
        </label>
        <label class="mt-3 block space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.apiKey') }}</span>
          <span class="relative block">
            <input v-model="form.evil0ctal_api_key" @input="dirty = true; keys.evil0ctal.clear = false"
              :placeholder="keyPlaceholder(keys.evil0ctal, 'dtk_...')"
              :type="showKeys.evil0ctal ? 'text' : 'password'" autocomplete="off" spellcheck="false"
              class="w-full rounded-lg border border-zinc-700 bg-zinc-950 py-1.5 pl-2.5 pr-12 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-indigo-500" />
            <button type="button" @click="showKeys.evil0ctal = !showKeys.evil0ctal"
              class="absolute inset-y-0 right-0 rounded-lg px-2 text-[11px] text-zinc-500 hover:text-indigo-300">
              {{ showKeys.evil0ctal ? t('settings.hideKey') : t('settings.showKey') }}
            </button>
          </span>
          <span class="block text-[11px] leading-4 text-zinc-500">
            {{ t('settings.evil0ctalNote') }}
            <button v-if="keys.evil0ctal.set && !keys.evil0ctal.clear" type="button" @click.prevent="clearKey('evil0ctal')"
              class="ml-1 text-zinc-500 underline hover:text-red-300">{{ t('settings.clearSavedKey') }}</button>
          </span>
        </label>
      </div>
      <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-5">
        <div class="mb-1 text-sm font-medium text-zinc-200">{{ t('settings.ytApiTitle') }}</div>
        <div class="mb-3 text-[11px] leading-4 text-zinc-500">
          {{ t('settings.ytApiNote1') }}
          <a href="https://console.cloud.google.com/apis/library/youtube.googleapis.com" target="_blank"
            class="text-indigo-400 hover:underline">Google Cloud Console</a>
          {{ t('settings.ytApiNote2') }}
        </div>
        <label class="block space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.apiKey') }}</span>
          <span class="relative block">
            <input v-model="form.yt_api_key" @input="dirty = true; keys.yt.clear = false"
              :placeholder="keyPlaceholder(keys.yt, 'AIza...')"
              :type="showKeys.yt ? 'text' : 'password'" autocomplete="off" spellcheck="false"
              class="w-full rounded-lg border border-zinc-700 bg-zinc-950 py-1.5 pl-2.5 pr-12 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-indigo-500" />
            <button type="button" @click="showKeys.yt = !showKeys.yt"
              class="absolute inset-y-0 right-0 rounded-lg px-2 text-[11px] text-zinc-500 hover:text-indigo-300">
              {{ showKeys.yt ? t('settings.hideKey') : t('settings.showKey') }}
            </button>
          </span>
          <button v-if="keys.yt.set && !keys.yt.clear" type="button" @click.prevent="clearKey('yt')"
            class="text-[11px] text-zinc-500 underline hover:text-red-300">{{ t('settings.clearSavedKey') }}</button>
        </label>
        <label class="mt-3 block space-y-1.5">
          <span class="text-xs text-zinc-400">{{ t('settings.regionCode') }}</span>
          <input v-model="form.yt_region" @input="dirty = true"
            class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 outline-none focus:border-indigo-500" />
        </label>
      </div>
      <div class="rounded-xl border border-zinc-800 bg-zinc-900/60 p-5 sm:col-span-2">
        <div class="mb-3 text-sm font-medium text-zinc-200">{{ t('settings.storageTitle') }}</div>
        <div class="space-y-2 text-[11px]">
          <div>
            <div class="mb-1 text-zinc-500">{{ t('settings.libraryRoot') }}</div>
            <div class="flex gap-1.5">
              <input readonly :value="meta?.library_root || ''"
                class="min-w-0 flex-1 rounded-lg border border-zinc-800 bg-zinc-950 px-2 py-1.5 font-mono text-zinc-400 outline-none" />
              <button @click="copyText(meta?.library_root || '')"
                class="shrink-0 rounded-lg border border-zinc-700 px-2.5 py-1.5 text-zinc-300 hover:border-indigo-500/60 hover:text-indigo-300">{{ t('settings.copyBtn') }}</button>
            </div>
          </div>
          <label class="block space-y-1">
            <span class="text-zinc-500">{{ t('settings.scheduleTimezone') }}</span>
            <input v-model="form.timezone" @input="dirty = true"
              class="w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2.5 py-1.5 font-mono text-xs text-zinc-200 outline-none focus:border-indigo-500" />
          </label>
        </div>
      </div>
    </div>

    <LocalizationSettings v-if="localization" v-model="localization"
      :key-states="localizationKeys" :saving="saving" :dirty="dirty" :invalid-field="invalidLocalizationField"
      @edit="editLocalization" @toggle-key="toggleLocalizationKey" />

    <!-- Bottom Save -->
    <div class="flex items-center justify-end gap-3">
      <span v-if="dirty" class="text-[11px] text-zinc-500">{{ t('settings.unsavedChanges') }}</span>
      <button :disabled="loading || !!loadError || saving || !dirty" @click="save"
        class="rounded-lg bg-indigo-500 px-4 py-1.5 text-xs font-medium text-white hover:bg-indigo-400 disabled:opacity-40">
        {{ saving ? t('settings.saving') : t('settings.saveBtn') }}
      </button>
    </div>

    </fieldset>

    <!-- Bilibili QR Modal -->
    <div v-if="qr.show" class="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-6" @click.self="closeQR">
      <div class="w-full max-w-xs overflow-hidden rounded-xl border border-zinc-700 bg-zinc-900 p-5 text-center">
        <div class="mb-1 text-sm font-medium">{{ t('settings.qrModalTitle') }}</div>
        <div class="mb-3 text-[11px] text-zinc-500">{{ t('settings.qrModalSub') }}</div>
        <img v-if="qr.dataUrl" :src="qr.dataUrl" class="mx-auto h-56 w-56 rounded-lg bg-white p-2" :alt="t('settings.qrAlt')" />
        <div class="mt-3 text-xs" :class="{
          'text-zinc-400': qr.status === 'waiting',
          'text-indigo-300': qr.status === 'scanned',
          'text-emerald-400': qr.status === 'success',
          'text-red-400': qr.status === 'expired',
        }">
          {{ {
            waiting: t('settings.qrWaiting'),
            scanned: t('settings.qrScanned'),
            success: `${t('settings.qrSuccess')}${qr.nickname ? ': ' + qr.nickname : ''}`,
            expired: t('settings.qrExpired'),
          }[qr.status] || qr.status }}
        </div>
        <div class="mt-3 flex justify-center gap-2">
          <button v-if="qr.status === 'expired'" @click="startQR" class="rounded-lg border border-zinc-700 px-3 py-1.5 text-xs text-zinc-300 hover:border-zinc-500">{{ t('settings.qrRegenerate') }}</button>
          <button @click="closeQR" class="rounded-lg border border-zinc-700 px-3 py-1.5 text-xs text-zinc-300 hover:border-zinc-500">{{ t('settings.qrClose') }}</button>
        </div>
      </div>
    </div>

    <!-- Persistent Browser Interactive Modal (Douyin / YouTube / TikTok) -->
    <div v-if="browserModal.show" class="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4" @click.self="closeBrowserModal">
      <div class="w-full max-w-4xl max-h-[94vh] overflow-y-auto rounded-xl border border-zinc-700 bg-zinc-900 p-4 sm:p-5">
        <div class="mb-2 flex items-start justify-between gap-3">
          <div>
            <div class="text-sm font-medium text-zinc-100">{{ t('settings.browserQrModalTitle', { platform: platformLabel(browserModal.platform) }) }}</div>
            <div class="mt-0.5 text-[11px] text-zinc-400">{{ t('settings.browserQrModalSub') }}</div>
          </div>
          <button @click="closeBrowserModal" class="shrink-0 rounded-lg border border-zinc-700 px-2.5 py-1 text-xs text-zinc-300 hover:border-zinc-500">
            {{ t('settings.qrClose') }}
          </button>
        </div>

        <div class="relative mx-auto w-full max-w-3xl aspect-[16/10] overflow-hidden rounded-lg border border-zinc-700 bg-zinc-950 select-none">
          <img
            v-if="browserModal.qrDataUrl"
            :src="browserModal.qrDataUrl"
            draggable="false"
            class="h-full w-full cursor-pointer object-contain select-none"
            :alt="t('settings.qrAlt')"
            @pointerdown="onViewportPointerDown"
            @pointerup="onViewportPointerUp"
            @wheel.prevent="onViewportWheel"
          />
          <div v-else class="flex h-full w-full items-center justify-center text-xs text-zinc-400">
            {{ t('settings.browserQrLoading') }}
          </div>
          <span
            v-if="browserModal.clickDot"
            class="pointer-events-none absolute size-5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-indigo-400 bg-indigo-400/20"
            :style="{ left: `${browserModal.clickDot.x}%`, top: `${browserModal.clickDot.y}%` }"
          />
        </div>

        <div class="mt-2.5 flex flex-wrap items-center justify-between gap-2 text-xs">
          <span :class="{
            'text-zinc-400': browserModal.stage === 'loading' || browserModal.stage === 'waiting',
            'text-amber-300': browserModal.stage === 'verify',
            'text-indigo-300': browserModal.stage === 'scanned',
            'text-emerald-400': browserModal.stage === 'success',
            'text-red-400': browserModal.stage === 'qr_expired' || browserModal.stage === 'error',
          }">
            {{ {
              loading: t('settings.browserQrLoading'),
              waiting: t('settings.browserQrWaiting'),
              scanned: t('settings.browserQrScanned'),
              verify: t('settings.browserQrVerify'),
              qr_expired: t('settings.browserQrExpired'),
              success: `${t('settings.qrSuccess')}${browserModal.nickname ? ': ' + browserModal.nickname : ''}`,
              error: browserModal.message || 'Error',
            }[browserModal.stage] || browserModal.message || browserModal.stage }}
          </span>
          <span class="text-[11px] text-zinc-500">{{ t('settings.browserInteractiveHint') }}</span>
        </div>

        <div class="mt-3 flex flex-wrap items-center gap-2">
          <input
            v-model="browserModal.inputText"
            type="text"
            :placeholder="t('settings.browserInputPlaceholder')"
            :disabled="browserLoginState[browserModal.platform] !== 'running'"
            @keydown.enter.prevent="sendModalText(true)"
            class="min-w-0 flex-1 rounded-lg border border-zinc-700 bg-zinc-950 px-3 py-1.5 text-xs text-zinc-200 placeholder-zinc-500 outline-none focus:border-indigo-500 disabled:opacity-40"
          />
          <button
            @click="sendModalText(false)"
            :disabled="!browserModal.inputText || browserLoginState[browserModal.platform] !== 'running'"
            class="rounded-lg bg-indigo-500 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-400 disabled:opacity-40">
            {{ t('settings.browserSendText') }}
          </button>
          <button
            @click="dispatchBrowserAction({ action: 'key', key: 'Enter' })"
            :disabled="browserLoginState[browserModal.platform] !== 'running'"
            class="rounded-lg border border-zinc-700 px-2.5 py-1.5 text-xs text-zinc-300 hover:border-zinc-500 disabled:opacity-40">
            {{ t('settings.browserPressEnter') }}
          </button>
          <button
            @click="dispatchBrowserAction({ action: 'key', key: 'Backspace' })"
            :disabled="browserLoginState[browserModal.platform] !== 'running'"
            class="rounded-lg border border-zinc-700 px-2.5 py-1.5 text-xs text-zinc-300 hover:border-zinc-500 disabled:opacity-40">
            {{ t('settings.browserPressBackspace') }}
          </button>
          <button @click="refreshBrowserQr" class="rounded-lg border border-zinc-700 px-3 py-1.5 text-xs text-zinc-300 hover:border-zinc-500">
            {{ t('settings.browserRefreshPage') }}
          </button>
          <button @click="closeBrowserModal" class="rounded-lg border border-zinc-700 px-3 py-1.5 text-xs text-zinc-300 hover:border-zinc-500">
            {{ t('settings.qrClose') }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
