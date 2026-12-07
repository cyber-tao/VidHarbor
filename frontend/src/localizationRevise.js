// Draft helpers for revising a completed localization task (compliance text + voices).
// A draft is { text: { [cueId]: { value, base } }, voice: { [speakerId]: { value, base } } };
// `base` is the value the server returned when the entry was edited, used to detect no-op edits.

export const REVISE_TEXT_MAX = 2000

export function emptyDraft() {
  return { text: {}, voice: {} }
}

export function textState(entry) {
  if (!entry) return 'same'
  const value = String(entry.value ?? '').trim()
  if (!value) return 'empty'
  if (value.length > REVISE_TEXT_MAX) return 'long'
  if (value === String(entry.base ?? '').trim()) return 'same'
  return 'changed'
}

export function voiceState(entry) {
  if (!entry || !entry.value || entry.value === entry.base) return 'same'
  return 'changed'
}

export function summarizeDraft(draft) {
  const out = { changed: 0, invalid: 0, textChanged: 0, voiceChanged: 0 }
  if (!draft) return out
  for (const entry of Object.values(draft.text || {})) {
    const st = textState(entry)
    if (st === 'changed') { out.textChanged++; out.changed++ }
    else if (st === 'empty' || st === 'long') out.invalid++
  }
  for (const entry of Object.values(draft.voice || {})) {
    if (voiceState(entry) === 'changed') { out.voiceChanged++; out.changed++ }
  }
  return out
}

export function buildRevisePayload(draft) {
  const text_overrides = {}
  const voice_overrides = {}
  for (const [id, entry] of Object.entries(draft?.text || {})) {
    if (textState(entry) === 'changed') text_overrides[id] = String(entry.value).trim()
  }
  for (const [id, entry] of Object.entries(draft?.voice || {})) {
    if (voiceState(entry) === 'changed') voice_overrides[id] = entry.value
  }
  const body = {}
  if (Object.keys(voice_overrides).length) body.voice_overrides = voice_overrides
  if (Object.keys(text_overrides).length) body.text_overrides = text_overrides
  return body
}
