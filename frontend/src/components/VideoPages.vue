<script setup>
import { t } from '../i18n.js'

defineProps({ page: Number, hasMore: Boolean, loading: Boolean, error: String })
defineEmits(['page'])
</script>

<template>
  <div v-if="error" role="alert" class="text-xs text-red-400">
    {{ error }} <button type="button" class="underline" @click="$emit('page', page)">{{ t('common.retry') }}</button>
  </div>
  <div v-else-if="page > 1 || hasMore" class="flex items-center gap-3 text-xs text-zinc-400">
    <button type="button" :disabled="loading || page <= 1" class="text-indigo-400 disabled:opacity-40"
      @click="$emit('page', page - 1)">{{ t('common.previous') }}</button>
    <span>{{ page }}</span>
    <button type="button" :disabled="loading || !hasMore" class="text-indigo-400 disabled:opacity-40"
      @click="$emit('page', page + 1)">{{ t('common.next') }}</button>
  </div>
</template>
