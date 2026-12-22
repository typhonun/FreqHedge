// src/composables/useChartTheme.js
// ECharts 主题适配：从 CSS 变量读取当前生效的颜色，随浅色/深色/系统主题切换自动重算。
import { computed } from 'vue'
import { usePrefStore, isDarkTheme } from '@/stores/prefStore'

const cssVar = (name, fallback) => {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return v || fallback
}

export function useChartTheme() {
  const prefStore = usePrefStore()

  const palette = computed(() => {
    // 依赖 themeTick：手动切换与系统主题变化都会递增，保证重算
    void prefStore.themeTick
    const dark = isDarkTheme(prefStore.prefs.theme)
    return {
      dark,
      axisText: cssVar('--text-muted', dark ? '#848e9c' : '#8b95a5'),
      splitLine: cssVar('--border-color', dark ? '#2b3139' : '#e4e7ed'),
      nameText: cssVar('--text-main', dark ? '#ffffff' : '#1f2329'),
      tooltipBg: cssVar('--bg-card', dark ? '#1e232f' : '#ffffff'),
      tooltipBorder: cssVar('--border-color', dark ? '#2b3139' : '#e4e7ed'),
      tooltipText: cssVar('--text-main', dark ? '#ffffff' : '#1f2329'),
    }
  })

  // 展开到 xAxis/yAxis 上：坐标轴文字、轴线、网格线
  const axisBase = computed(() => ({
    axisLabel: { color: palette.value.axisText },
    axisLine: { lineStyle: { color: palette.value.splitLine } },
    splitLine: { lineStyle: { color: palette.value.splitLine } },
  }))

  // 展开到 tooltip 上
  const tooltipBase = computed(() => ({
    backgroundColor: palette.value.tooltipBg,
    borderColor: palette.value.tooltipBorder,
    borderWidth: 1,
    textStyle: { color: palette.value.tooltipText },
  }))

  return { palette, axisBase, tooltipBase }
}
