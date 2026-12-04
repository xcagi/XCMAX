<script setup lang="ts">
import XiaoCLifeControl from '../../../../../成都修茈科技有限公司/MODstore_deploy/market/src/components/floating-agent/XiaoCLifeControl.vue'
import type { XiaoCLifeState } from '../../../../../成都修茈科技有限公司/MODstore_deploy/market/src/application/xiaocLifeApi'
import type { XiaoCLifeSettingsApi } from '../../../../../成都修茈科技有限公司/MODstore_deploy/market/src/composables/useXiaoCLife'
import api from '@/api/core'
import { useAccountProfileStore } from '@/stores/accountProfile'

const account = useAccountProfileStore()
const endpoint = '/api/xcmax/market-proxy/agent/butler/life'
const settings: XiaoCLifeSettingsApi = {
  read: () => api.get<XiaoCLifeState>(endpoint),
  update: (expectedRevision, change) => api.put<XiaoCLifeState>(endpoint, {
    ...change, expected_revision: expectedRevision,
  }),
}
</script>

<template>
  <XiaoCLifeControl
    v-if="account.loaded && account.isAdminAccount && !account.isImpersonating && account.localUserId !== null"
    :owner="account.localUserId"
    :api="settings"
    compact
    light
  />
</template>
