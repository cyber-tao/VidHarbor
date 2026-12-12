import { beforeEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { join } from 'node:path'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../src/api.js'
import { setLocale, t } from '../src/i18n.js'
import { useEvents } from '../src/stores.js'
import {
  resolvedProviders, draftOptions, scheduleOptions, visibilityFor, localDateTime, scheduledTime,
} from '../src/forms.js'

beforeEach(() => setActivePinia(createPinia()))

test('short SSE replay keeps older pages and never revives a deletion', async () => {
  const events = useEvents()
  const rows = Array.from({ length: 150 }, (_, i) => ({ id: i + 1, updated_at: '2026-01-02' }))
  events.mergeRows('uploads', rows)
  events.mergeRows('uploads', [{ id: 121, updated_at: '2026-01-03', status: 'completed' }])
  events.mergeRows('uploads', rows.slice(-50))
  assert.equal(events.uploads[121].status, 'completed')
  assert.equal(events.uploadList.length, 150)
  events.mergeRows('uploads', [{ id: 121, deleted: true }])
  events.mergeRows('uploads', rows)
  assert.equal(events.uploads[121], undefined)
})

test('new records may reuse an ID without being removed by stale events', () => {
  const events = useEvents()
  const first = { id: 7, created_at: '2026-01-01', execution_id: 'first' }
  const next = { id: 7, created_at: '2026-01-02', execution_id: 'next' }
  events.mergeRows('uploads', [first, { ...first, deleted: true }, first])
  assert.equal(events.uploads[7], undefined)
  events.mergeRows('uploads', [next, { ...first, deleted: true }, first])
  assert.equal(events.uploads[7].execution_id, 'next')
})

test('download creation and retry cannot roll back a task already running', () => {
  const events = useEvents()
  events.mergeRows('tasks', [{ id: 9, status: 'pending', updated_at: '2026-01-01' }])
  events.mergeRows('tasks', [{ id: 9, status: 'running', updated_at: '2026-01-02' }])
  events.mergeRows('tasks', [{ id: 9, status: 'pending', updated_at: '2026-01-01' }])
  assert.deepEqual(events.taskList.map(t => t.status), ['running'])
})

test('pagination merges earlier pages and keeps global counts', async t => {
  const events = useEvents()
  t.mock.method(api, 'listUploads', async ({page, page_size}) => ({
    uploads: Array.from({ length: page_size }, (_, i) => ({ id: (page - 1) * page_size + i + 1 })),
    total: 150, active_count: 98,
  }))
  await events.refreshQueue('uploads')
  await events.loadMore('uploads')
  assert.equal(events.uploadList.length, 100)
  assert.equal(events.queues.uploads.total, 150)
  assert.equal(events.activeUploadCount, 98)
  await events.refreshQueue('uploads')
  assert.equal(events.uploadList.length, 100)
})

test('cancel and delete always carry a distinct intent', async t => {
  const del = t.mock.method(api, 'del', path => path)
  for (const name of ['Task', 'Upload', 'LocalizationBatch']) {
    const item = name === 'LocalizationBatch' ? 7 : { id: 7, created_at: 'today', updated_at: 'now', execution_id: 'first' }
    const cancel = api['cancel' + name](item)
    const remove = api['delete' + name](item)
    assert.match(cancel, /7\?intent=cancel/)
    assert.match(remove, /7\?intent=delete/)
    if (name === 'Upload') {
      assert.match(cancel, /expected_execution_id=first/)
      assert.match(remove, /expected_updated_at=now/)
    }
    if (name === 'Task') assert.match(remove, /expected_created_at=today/)
  }
  assert.equal(del.mock.callCount(), 6)
})

test('schedule overrides round-trip omitted, disabled and explicit settings', () => {
  for (const opts of [{}, { audio_langs: ['de'], sub_langs: [] }, { max_height: 0, codec: 'h264', audio_langs: [] }]) {
    const draft = draftOptions(opts)
    assert.deepEqual(scheduleOptions(draft), opts)
  }
})

test('console labels and upload states resolve in both languages', () => {
  const root = fileURLToPath(new URL('../src', import.meta.url))
  const labels = new Set()
  for (const file of readdirSync(root, { recursive: true })) {
    if (!/\.(vue|js)$/.test(file)) continue
    const source = readFileSync(join(root, file), 'utf8')
    for (const match of source.matchAll(/\bt\(['"]([\w.]+)['"]\s*[,)]/g)) labels.add(match[1])
  }
  for (const status of ['pending', 'deferred', 'confirmed', 'failed', 'uncertain']) {
    labels.add('uploads.subtitleStatus.' + status)
  }
  for (const status of ['not_submitted', 'uncertain', 'confirmed']) labels.add('uploads.receipt.' + status)
  for (const lang of ['zh', 'en']) {
    setLocale(lang)
    for (const key of labels) assert.notEqual(t(key), key, lang + ' ' + key)
  }
})

test('source defaults use the server-resolved provider per stage', () => {
  assert.deepEqual(resolvedProviders({llm:'volc', asr:'volc', tts:'volc'}), {llm:'volc',asr:'volc',tts:'volc'})
  assert.deepEqual(resolvedProviders({llm:'volc',asr:'openai',tts:'volc'}, {tts:'openai'}), {llm:'volc',asr:'openai',tts:'openai'})
})

test('switching source cannot promote private to public and invalid dates fail closed', () => {
  const cap = {default_visibility:'public',visibilities:['public','private']}
  assert.equal(visibilityFor(cap, 'private'), 'private')
  assert.equal(visibilityFor(cap, 'scheduled'), 'private')
  assert.equal(visibilityFor({ ...cap, visibilities: ['draft', 'public'] }, 'private'), 'draft')
  assert.equal(scheduledTime('scheduled', 'bad'), null)
  assert.equal(scheduledTime('private', '2030-02-01T10:00'), null)
  const time = '2030-02-01T10:00'
  assert.equal(localDateTime(scheduledTime('scheduled', time)), time)
})
