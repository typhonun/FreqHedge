// src/composables/useExchangeAccounts.js
// 交易所账户地址簿：数据持久化在后端 exchange_accounts 表（密钥服务端加密），
// 前端只拿到脱敏副本（apiSecret="***"，apiKey="****后4位"）。
// localStorage 仅保留一次性迁移标记，不再存储账户数据。
import { ref, computed } from 'vue'
import axios from 'axios'

const STORAGE_KEY = 'exchange_api_accounts_v1'   // 旧版 localStorage key，仅用于一次性迁移
const MIGRATED_KEY = 'exchange_accounts_migrated_v1'
const DEFAULT_SIM_ACCOUNT_ID = '__sim_binance_default__'

const accounts = ref([])
let loadPromise = null

const createDefaultSimulationAccount = () => ({
  id: DEFAULT_SIM_ACCOUNT_ID,
  exchange: 'binance',
  alias: '默认模拟账户',
  apiKey: '',
  apiSecret: '',
  passphrase: '',
  permissions: ['read', 'trade'],
  isDefault: true,
  isSimulation: true,
  isProtected: true,
  totalCapital: 10000,
  status: 'ok',
  lastChecked: '',
})

const ensureDefaultSimulationAccount = async () => {
  if (accounts.value.some((a) => a.isSimulation)) return
  try {
    await axios.post('/exchange/accounts', createDefaultSimulationAccount())
  } catch (e) {
    console.warn('[useExchangeAccounts] create default sim account failed', e)
  }
}

/** 一次性迁移：把旧版 localStorage 里的账户导入后端地址簿 */
const migrateFromLocalStorage = async () => {
  if (localStorage.getItem(MIGRATED_KEY)) return
  let legacy = []
  try {
    legacy = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]')
  } catch {
    legacy = []
  }
  if (!Array.isArray(legacy) || !legacy.length) {
    localStorage.setItem(MIGRATED_KEY, '1')
    return
  }
  const existingIds = new Set(accounts.value.map((a) => a.id))
  for (const acc of legacy) {
    if (!acc?.id || existingIds.has(acc.id)) continue
    try {
      // 旧数据是明文，直接导入；后端 upsert 会加密落库
      await axios.post('/exchange/accounts', acc)
      existingIds.add(acc.id)
    } catch (e) {
      console.warn('[useExchangeAccounts] migrate account failed', acc?.id, e)
    }
  }
  localStorage.setItem(MIGRATED_KEY, '1')
  localStorage.removeItem(STORAGE_KEY)
}

const load = async () => {
  const { data } = await axios.get('/exchange/accounts')
  accounts.value = (data?.accounts || []).map((a) => ({
    ...a,
    totalCapital: a.totalCapital == null ? 0 : Number(a.totalCapital),
  }))
  await ensureDefaultSimulationAccount()
  await migrateFromLocalStorage()
  // 迁移/补默认账户后重新拉一次，保证 accounts 与后端一致
  const { data: fresh } = await axios.get('/exchange/accounts')
  accounts.value = (fresh?.accounts || []).map((a) => ({
    ...a,
    totalCapital: a.totalCapital == null ? 0 : Number(a.totalCapital),
  }))
}

/** 幂等加载：多组件并发调用只发一次请求 */
const ensureLoaded = () => {
  if (!loadPromise) {
    loadPromise = load().catch((e) => {
      console.warn('[useExchangeAccounts] load failed', e)
      accounts.value = []
    }).finally(() => { loadPromise = null })
  }
  return loadPromise
}

const reload = async () => {
  await ensureLoaded()
  await load()
}

const defaultAccount = computed(() => accounts.value.find((a) => a.isDefault) || null)
const getById = (id) => accounts.value.find((a) => a.id === id) || null
const totalCapital = (isSimulation, accountId = null) => {
  const total = accounts.value
    .filter((account) => Boolean(account.isSimulation) === Boolean(isSimulation))
    .filter((account) => accountId == null || account.id === accountId)
    .reduce((sum, account) => sum + Math.max(0, Number(account.totalCapital) || 0), 0)
  return total
}

/**
 * 刷新实盘账户余额：后端逐个拉钱包并回写 totalCapital/status。
 * accountId 传 null/undefined 刷新全部实盘账户。
 */
const refreshLiveBalances = async (accountId = null) => {
  if (accountId != null) {
    const acc = getById(accountId)
    if (!acc || acc.isSimulation || !acc.apiKey) return
    try {
      const { data } = await axios.post(`/exchange/accounts/${encodeURIComponent(accountId)}/refresh`)
      if (data?.account) {
        const idx = accounts.value.findIndex((a) => a.id === accountId)
        if (idx >= 0) accounts.value[idx] = { ...accounts.value[idx], ...data.account }
      }
    } catch (e) {
      console.warn('[useExchangeAccounts] refresh balance failed', accountId, e)
    }
    return
  }
  try {
    const { data } = await axios.post('/exchange/accounts/refresh-all')
    if (data?.accounts) {
      accounts.value = data.accounts.map((a) => ({
        ...a,
        totalCapital: a.totalCapital == null ? 0 : Number(a.totalCapital),
      }))
    }
  } catch (e) {
    console.warn('[useExchangeAccounts] refresh all balances failed', e)
  }
}

export function useExchangeAccounts() {
  // 首次使用时触发拉取（调用方均在登录守卫之后，不会在未登录页发请求）
  ensureLoaded()
  return {
    accounts,
    defaultAccount,
    totalCapital,
    refreshLiveBalances,
    getById,
    reload,
    ensureLoaded,
    // 兼容旧调用：账户已由后端持久化，save 不再需要
    save: () => {},
  }
}
