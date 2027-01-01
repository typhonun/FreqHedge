// src/stores/licenseStore.js
import { defineStore } from 'pinia'
import { licenseApi } from '@/api/license'

export const useLicenseStore = defineStore('license', {
  state: () => ({
    status: null,
    loaded: false,
    loading: false,
  }),
  getters: {
    // 只有后端明确返回 enforced=true 才视为启用门控；未加载/自托管默认 false
    enforced: (s) => s.status?.enforced === true,
    effective: (s) => (s.status?.enforced === true ? (s.status?.effective || 'unlicensed') : 'dev'),
    plan: (s) => s.status?.plan || 'free',
    features: (s) => s.status?.features || [],
    limits: (s) => s.status?.limits || {},
    usage: (s) => s.status?.usage || {},
    isExpired: (s) => s.status?.enforced === true && s.status?.effective === 'expired',
    isFree: (s) => (s.status?.plan || 'free') === 'free',
  },
  actions: {
    async fetchStatus() {
      this.loading = true
      try {
        const { data } = await licenseApi.status()
        this.status = data
      } finally {
        this.loading = false
        this.loaded = true
      }
      return this.status
    },
    async activate(licenseKey) {
      const { data } = await licenseApi.activate(licenseKey)
      this.status = data
      return data
    },
    async deactivate() {
      const { data } = await licenseApi.deactivate()
      this.status = data
      return data
    },
    async refresh() {
      const { data } = await licenseApi.refresh()
      this.status = data
      return data
    },
    hasFeature(name) {
      if (!this.enforced) return true
      return this.features.includes(name)
    },
    quotaReached(resource) {
      if (!this.enforced) return false
      const limit = this.limits?.[resource]
      if (limit === undefined || limit === null) return false
      return (this.usage?.[resource] ?? 0) >= limit
    },
    // 手动刷新状态（供订阅页调用）
  },
})
