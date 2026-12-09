import { reactive } from 'vue'
import { isZh } from './i18n.js'

// 可选访问令牌（服务端设置 VIDHARBOR_TOKEN）：浏览器用令牌换取 HttpOnly 会话 Cookie，
// 之后 fetch / SSE / <video> 等同源请求自动携带；任何请求收到 401 时界面弹出令牌输入
export const access = reactive({ denied: false })

async function req(path, options = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  })
  if (res.status === 401) access.denied = true
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`
    try {
      const body = await res.json()
      if (body.detail) detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)
    } catch { /* ignore */ }
    throw new Error(detail)
  }
  return res.json()
}

export const api = {
  get: (path) => req(path),
  post: (path, data) => req(path, { method: 'POST', body: JSON.stringify(data ?? {}) }),
  put: (path, data) => req(path, { method: 'PUT', body: JSON.stringify(data ?? {}) }),
  del: (path) => req(path, { method: 'DELETE' }),

  // 访问令牌会话
  sessionStatus: () => api.get('/api/auth/session'),
  createSession: (token) => api.post('/api/auth/session', { token }),

  // tasks
  createTasks: (urls, options = null) => api.post('/api/tasks', { urls, options }),
  listTasks: (scheduleId = 0) => api.get(`/api/tasks${scheduleId ? `?schedule_id=${scheduleId}` : ''}`),
  cancelTask: (id) => api.del(`/api/tasks/${id}`),
  retryTask: (id) => api.post(`/api/tasks/${id}/retry`),

  // charts（category + period 时间段）
  getCharts: (platform, category, period = '', refresh = false) =>
    api.get(`/api/charts/${platform}?category=${encodeURIComponent(category)}&period=${encodeURIComponent(period)}${refresh ? '&refresh=true' : ''}`),
  chartsMeta: (platform) => api.get(`/api/charts/${platform}?meta=true`),

  // stats & videos & tags
  stats: () => api.get('/api/stats'),
  videos: (params) => api.get('/api/videos?' + new URLSearchParams(params).toString()),
  video: (id) => api.get(`/api/videos/${id}`),
  deleteVideo: (id) => api.del(`/api/videos/${id}?delete_files=true`),
  tags: (params = {}) => api.get('/api/tags?' + new URLSearchParams(params).toString()),

  // settings
  getSettings: () => api.get('/api/settings'),
  volcVoiceCatalog: () => api.get('/api/settings/localization/volc-voices'),
  putSettings: (patch) => api.put('/api/settings', patch),
  testLocalization: (provider, capability, cloneAuthorized = false) =>
    api.post('/api/settings/localization/test', { provider, capability, clone_authorized: cloneAuthorized }),

  localizations: (videoId) => api.get(`/api/videos/${videoId}/localizations`),
  localizationSource: (videoId) => api.get(`/api/videos/${videoId}/localizations/source`),
  createLocalization: (videoId, data) => api.post(`/api/videos/${videoId}/localizations`, data),
  cancelLocalization: (videoId, id) => api.del(`/api/videos/${videoId}/localizations/${id}`),
  deleteLocalizationResult: (videoId, id) => api.del(`/api/videos/${videoId}/localizations/${id}/result`),
  retryLocalization: (videoId, id) => api.post(`/api/videos/${videoId}/localizations/${id}/retry`),
  redubLocalization: (videoId, id, body = undefined) => api.post(`/api/videos/${videoId}/localizations/${id}/redub`, body),

  reviseLocalization: (videoId, id, body) => api.post(`/api/videos/${videoId}/localizations/${id}/revise`, body),

  // first-level localization workbench
  listLocalizations: (params = {}) => {
    const clean = Object.fromEntries(Object.entries(params).filter(([, v]) => v !== '' && v != null))
    return api.get('/api/localizations?' + new URLSearchParams(clean).toString())
  },
  createGlobalLocalization: (data) => api.post('/api/localizations', data),
  getLocalizationBatch: (batchId) => api.get(`/api/localizations/${batchId}`),
  deleteLocalizationBatch: (batchId) => api.del(`/api/localizations/${batchId}`),
  retryLocalizationBatch: (batchId, body = undefined) => api.post(`/api/localizations/${batchId}/retry`, body),
  getSharedStageDetail: (batchId, stage) => api.get(`/api/localizations/${batchId}/stages/${stage}`),
  getLanguageStageDetail: (batchId, taskId, stage) => api.get(`/api/localizations/${batchId}/languages/${taskId}/stages/${stage}`),

  // auth / cookies
  cookiesStatus: () => api.get('/api/auth/cookies'),
  createBiliQR: () => api.post('/api/auth/bilibili/qr'),
  pollBiliQR: (key) => api.get(`/api/auth/bilibili/qr/${key}`),
  uploadCookies: (platform, file) => {
    const form = new FormData()
    form.append('file', file)
    return fetch(`/api/auth/cookies/${platform}/upload`, { method: 'POST', body: form })
      .then(async (res) => {
        if (res.status === 401) access.denied = true
        if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || (isZh.value ? '上传失败' : 'Upload failed'))
        return res.json()
      })
  },
  importCookies: (platform, browser, profile = '') =>
    api.post(`/api/auth/cookies/${platform}/import`, { browser, profile }),
  startBrowserLogin: (platform) => api.post(`/api/auth/browser-login/${platform}`),
  pollBrowserLogin: (platform) => api.get(`/api/auth/browser-login/${platform}`),
  refreshBrowserLogin: (platform) => api.post(`/api/auth/browser-login/${platform}/refresh`),
  sendBrowserLoginAction: (platform, payload) => api.post(`/api/auth/browser-login/${platform}/action`, payload),
  cancelBrowserLogin: (platform) => api.del(`/api/auth/browser-login/${platform}`),
  deleteCookies: (platform) => api.del(`/api/auth/cookies/${platform}`),

  // schedules（定时任务）
  listSchedules: () => api.get('/api/schedules'),
  createSchedule: (data) => api.post('/api/schedules', data),
  updateSchedule: (id, data) => api.put(`/api/schedules/${id}`, data),
  deleteSchedule: (id) => api.del(`/api/schedules/${id}`),
  toggleSchedule: (id) => api.post(`/api/schedules/${id}/toggle`),
  runSchedule: (id) => api.post(`/api/schedules/${id}/run`),

  // platform uploads
  uploadPlatforms: () => api.get('/api/uploads/platforms'),
  checkUploadPlatform: (platform) => api.post(`/api/uploads/platforms/${platform}/check`),
  uploadSources: (videoId) => api.get(`/api/uploads/sources/${videoId}`),
  generateUploadMetadata: (data) => api.post('/api/uploads/generate-metadata', data),
  listUploads: (params = {}) => {
    const clean = Object.fromEntries(Object.entries(params).filter(([, v]) => v !== '' && v != null))
    return api.get('/api/uploads?' + new URLSearchParams(clean).toString())
  },
  createUpload: (data) => api.post('/api/uploads', data),
  getUpload: (id) => api.get(`/api/uploads/${id}`),
  updateUpload: (id, data) => api.put(`/api/uploads/${id}`, data),
  retryUpload: (id, body = undefined) => api.post(`/api/uploads/${id}/retry`, body),
  retryUploadSubtitle: (id) => api.post(`/api/uploads/${id}/upload-subtitle`),
  deleteUpload: (id) => api.del(`/api/uploads/${id}`),
}
