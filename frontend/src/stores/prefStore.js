// src/stores/prefStore.js
// 全局用户偏好：localStorage 持久化（设备级 UI 配置，不涉及账号数据）。
// 主题模式 dark/light/auto；auto 跟随系统 prefers-color-scheme。
import { defineStore } from 'pinia'
import { BOT_DEFAULTS } from '@/config/botDefaults.js'

export const PREF_STORAGE_KEY = 'user_preferences_v1'

export const PREF_DEFAULTS = {
  // 外观
  theme: 'auto',              // dark / light / auto（跟随系统）
  primaryColor: '#2bbdf6',

  // 交易偏好（新建机器人默认值；默认值与 BOT_DEFAULTS 对齐，避免未配置用户行为突变）
  defaultLeverage: BOT_DEFAULTS.leverage,
  defaultCapital: BOT_DEFAULTS.capital,
  defaultStakeAmount: BOT_DEFAULTS.stakeAmount,

  // 数据与展示
  defaultBacktestRange: '60',   // 天：7/30/60/90/180/365
  profitPeriod: 'all',          // today/7d/30d/all → 映射后端 1D/7D/30D/ALL
  autoRefresh: 10,              // 秒：0=关闭，5/10/30/60

  // 通知（待开发：后端暂无通知通道，仅占位）
  notifyRiskTrigger: true,
  notifyOrder: false,
  notifyBotError: true,
  notifyDailyReport: false,
}

const systemThemeQuery =
  typeof window !== 'undefined' && window.matchMedia
    ? window.matchMedia('(prefers-color-scheme: dark)')
    : null

export const isDarkTheme = (theme) => {
  if (theme === 'dark') return true
  if (theme === 'light') return false
  return systemThemeQuery ? systemThemeQuery.matches : true
}

export const usePrefStore = defineStore('prefs', {
  state: () => ({
    prefs: { ...PREF_DEFAULTS },
    loaded: false,
    themeTick: 0,   // 每次 applyTheme 递增，供图表等非 CSS 消费方感知主题变化（含系统主题切换）
  }),
  actions: {
    load() {
      try {
        const raw = localStorage.getItem(PREF_STORAGE_KEY)
        if (raw) Object.assign(this.prefs, PREF_DEFAULTS, JSON.parse(raw))
      } catch (e) {
        console.warn('[prefs] load failed', e)
      }
      this.loaded = true
      this._bindSystemTheme()
      this.applyTheme()
    },
    save() {
      try {
        localStorage.setItem(PREF_STORAGE_KEY, JSON.stringify(this.prefs))
      } catch (e) {
        console.warn('[prefs] save failed', e)
      }
      this.applyTheme()
    },
    _bindSystemTheme() {
      if (this._systemThemeBound || !systemThemeQuery) return
      this._systemThemeBound = true
      const handler = () => {
        if ((this.prefs.theme || 'auto') === 'auto') this.applyTheme()
      }
      if (systemThemeQuery.addEventListener) systemThemeQuery.addEventListener('change', handler)
      else systemThemeQuery.addListener(handler)
    },
    applyTheme() {
      const root = document.documentElement
      const theme = this.prefs.theme || 'auto'
      root.dataset.theme = theme
      // Element Plus 暗色变量由 html.dark 驱动
      root.classList.toggle('dark', isDarkTheme(theme))
      root.style.setProperty('--primary-color', this.prefs.primaryColor)
      this.themeTick++
    },
    reset() {
      this.prefs = { ...PREF_DEFAULTS }
      localStorage.removeItem(PREF_STORAGE_KEY)
      this.applyTheme()
    },
  },
})
