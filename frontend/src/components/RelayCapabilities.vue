<script setup lang="ts">
import { diagnosticLabel, relayStatusLabel, type NetworkNode } from '../api'

defineProps<{ capabilities: NetworkNode['relay_capabilities'] }>()
const protocols = { udp: 'UDP 中继', tcp: 'TCP 中继 (RFC 6062)' } as const
</script>

<template>
  <div class="relay-capabilities">
    <div v-for="(label, key) in protocols" :key="key">
      <small>{{ label }}</small>
      <span class="state-chip" :data-state="capabilities?.[key]?.status ?? 'untested'"
        :title="capabilities?.[key]?.error ? diagnosticLabel(capabilities[key].error!) : undefined">
        {{ relayStatusLabel(capabilities?.[key]?.status ?? 'untested', capabilities?.[key]?.error) }}
      </span>
    </div>
  </div>
</template>
