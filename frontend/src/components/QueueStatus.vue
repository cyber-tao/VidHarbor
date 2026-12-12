<script setup>
import { computed } from 'vue'
import { useEvents } from '../stores.js'
import { t } from '../i18n.js'

const props = defineProps({ kind: { type: String, required: true } })
const events = useEvents()
const queue = computed(() => events.queues[props.kind])
const count = computed(() => Object.keys(events[props.kind]).length)
</script>

<template>
  <div class="flex flex-wrap items-center gap-2 text-xs text-zinc-400" role="status">
    <template v-if="queue.error">
      <span class="break-words text-red-400">{{ queue.error }}</span>
      <button class="text-indigo-400 underline" @click="events.refreshQueue(kind)">{{ t('common.retry') }}</button>
    </template>
    <template v-else>
      <span v-if="queue.total != null">{{ t('common.loaded', { n: count, total: Math.max(count, queue.total) }) }}</span>
      <span v-if="queue.loading">{{ t('common.loading') }}</span>
      <button v-else-if="count < queue.total" class="text-indigo-400 underline" @click="events.loadMore(kind)">
        {{ t('common.more') }}
      </button>
    </template>
  </div>
</template>
