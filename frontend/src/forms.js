// A missing field inherits the global setting. An explicit [] disables that language preference.
export function draftOptions(options = {}) {
  return {
    useDefault: !Object.keys(options).length,
    max_height: options.max_height ?? '',
    codec: options.codec ?? '',
    sub_langs: (options.sub_langs ?? []).join(', '),
    audio_langs: (options.audio_langs ?? []).join(', '),
    subDefault: options.sub_langs == null,
    audioDefault: options.audio_langs == null,
  }
}

export function scheduleOptions(draft) {
  if (draft.useDefault) return {}
  const opts = {}
  if (draft.max_height !== '') opts.max_height = Number(draft.max_height)
  if (draft.codec) opts.codec = draft.codec
  for (const key of ['audio', 'sub']) {
    if (!draft[key + 'Default']) {
      const field = key + '_langs'
      opts[field] = draft[field].split(/[,，]/).map(s => s.trim()).filter(Boolean)
    }
  }
  return opts
}

export function resolvedProviders(defaults, choices = {}) {
  return Object.fromEntries(['llm', 'asr', 'tts'].map(key => [key, choices[key] || defaults[key]]))
}

export function visibilityFor(cap, selected) {
  if (!selected) return cap.default_visibility
  if (cap.visibilities.includes(selected)) return selected
  return cap.visibilities.find(value => ['private', 'draft'].includes(value)) || ''
}

export function localDateTime(iso) {
  if (!iso) return ''
  const time = new Date(iso)
  if (Number.isNaN(time.getTime())) return ''
  return new Date(time.getTime() - time.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

export function scheduledTime(visibility, input) {
  if (visibility !== 'scheduled' || !input) return null
  const date = new Date(input)
  // Reject nonexistent wall-clock times at a daylight-saving transition.
  return localDateTime(date) === input ? date.toISOString() : null
}

export const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone
