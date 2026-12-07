import { ref, watch } from 'vue'

const loadExpandedState = storageKey => {
  if (typeof window === 'undefined') return {}

  try {
    const raw = window.localStorage.getItem(storageKey)
    if (!raw) return {}

    const stored = JSON.parse(raw)
    if (!stored || typeof stored !== 'object' || Array.isArray(stored)) return {}
    return Object.fromEntries(
      Object.entries(stored).filter(([, expanded]) => typeof expanded === 'boolean')
    )
  } catch (error) {
    console.warn(`[useGroupExpansion] failed to load ${storageKey}`, error)
    return {}
  }
}

export function useGroupExpansion(groupIds, storageKey) {
  const expandedByGroup = ref(loadExpandedState(storageKey))

  const save = () => {
    if (typeof window !== 'undefined') {
      try {
        window.localStorage.setItem(storageKey, JSON.stringify(expandedByGroup.value))
      } catch (error) {
        console.warn(`[useGroupExpansion] failed to save ${storageKey}`, error)
      }
    }
  }

  watch(
    groupIds,
    ids => {
      const next = { ...expandedByGroup.value }
      let changed = false
      for (const id of ids) {
        const key = String(id)
        if (!Object.prototype.hasOwnProperty.call(next, key)) {
          next[key] = true
          changed = true
        }
      }
      if (changed) {
        expandedByGroup.value = next
        save()
      }
    },
    { immediate: true }
  )

  const isExpanded = id => expandedByGroup.value[String(id)] === true
  const toggleGroup = id => {
    const key = String(id)
    expandedByGroup.value = {
      ...expandedByGroup.value,
      [key]: !isExpanded(id),
    }
    save()
  }

  return { isExpanded, toggleGroup }
}
