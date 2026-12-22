<template>
  <div class="dashboard-page">
    <el-row :gutter="20">
      <el-col :span="16">
        <AccountCard
          v-model="accountSelected"
          :summary="store.summary"
          :floating="store.floating"
          :balanceCurve="store.balanceCurve"
          :exchanges="exchanges"
          @change="onAccountChange"
          @periodChange="onPeriodChange"
        />
      </el-col>
      <el-col :span="8">
        <ExposureCard :summary="store.summary" />
      </el-col>
    </el-row>

    <ProfitCurve
      v-model="profitSelected"
      :data="store.profitCurve"
      :botList="botList"
      :model-period="profitPeriod"
      @change="onProfitChange"
      @periodChange="onProfitPeriodChange"
    />

    <!-- ★ 快速跳转卡片 -->
    <el-row :gutter="20">
      <el-col :span="12">
        <el-card class="jump-card" shadow="hover" @click="goPositions">
          <div class="jump-inner">
            <div>
              <div class="jump-title">当前持仓</div>
              <div class="jump-value">{{ positionCount }}</div>
            </div>
            <el-icon class="jump-arrow"><ArrowRight /></el-icon>
          </div>
        </el-card>
      </el-col>
      <el-col :span="12">
        <el-card class="jump-card" shadow="hover" @click="goPositions">
          <div class="jump-inner">
            <div>
              <div class="jump-title">已平仓交易</div>
              <div class="jump-value">{{ closedCount }}</div>
            </div>
            <el-icon class="jump-arrow"><ArrowRight /></el-icon>
          </div>
        </el-card>
      </el-col>
    </el-row>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, onActivated, onDeactivated, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowRight } from '@element-plus/icons-vue'

import AccountCard from '@features/dashboard/components/AccountCard.vue'
import ExposureCard from '@features/dashboard/components/ExposureCard.vue'
import ProfitCurve from '@features/dashboard/components/ProfitCurve.vue'

import { useTradeStore } from '@/stores/tradeStore'
import { useModeStore } from '@/stores/modeStore'
import { useBotStore } from '@/stores/botStore'
import { useExchangeAccounts } from '@/composables/useExchangeAccounts'
import { usePrefStore } from '@/stores/prefStore'

const router = useRouter()
const store = useTradeStore()
const modeStore = useModeStore()
const botStore = useBotStore()
const exchangeStore = useExchangeAccounts()
const prefStore = usePrefStore()

// 两个独立的下拉框
const accountSelected = ref('__total__')
const profitSelected = ref('__total__')

// 新增：记录当前曲线选择的周期
const currentPeriod = ref('1D')
// 「偏好-收益展示周期」→ 后端 period 值（today→1D, 7d→7D, 30d→30D, all→ALL）
const PROFIT_PERIOD_MAP = { today: '1D', '7d': '7D', '30d': '30D', all: 'ALL' }
const profitPeriod = ref(PROFIT_PERIOD_MAP[prefStore.prefs.profitPeriod] || 'ALL')
// 「偏好-列表自动刷新」：0=关闭轮询，仅手动刷新
const pollMs = computed(() => {
  const sec = Number(prefStore.prefs.autoRefresh) || 0
  return sec > 0 ? sec * 1000 : 0
})

const botList = computed(() => [
  ...botStore.state.bots.map(b => ({ id: b.id, name: b.name })),
  ...botStore.state.archivedBots.map(b => ({
    id: b.id,
    name: b.name,
    deleted: true,
  })),
])
const exchangeLabels = {
  binance: 'Binance 币安', okx: 'OKX 欧易', bybit: 'Bybit',
  kucoin: 'KuCoin', gate: 'Gate.io 芝麻开门', huobi: 'HTX 火币',
}
const exchanges = computed(() => exchangeStore.accounts.value
  .filter(account => Boolean(account.isSimulation) === modeStore.isSimulation.value)
  .map(account => ({
    value: account.id,
    label: `${exchangeLabels[account.exchange] || account.exchange} · ${account.alias || '未命名账户'}`,
  })))

const toBotId = (v) => (v === '__total__' ? null : v)

// 快速跳转卡片
const positionCount = computed(() => {
  const p = store.positions || {}
  return (p.long?.length || 0) + (p.short?.length || 0)
})
const closedCount = computed(() => {
  const p = store.closedPositions || {}
  return (p.long?.length || 0) + (p.short?.length || 0)
})
const goPositions = () => router.push({ name: 'Positions' })

// 定时器
let timer = null
let historyTimer = null

// 1. 账户汇总和曲线统一走同一套权益口径
const fetchBalanceCurve = async (accountId, period) => {
  await store.refreshAccount(null, period, accountId)
}

// 2. 周期切换事件（由 AccountCard -> BalanceCurve 触发）
const onPeriodChange = async (newPeriod) => {
  currentPeriod.value = newPeriod
  await fetchBalanceCurve(accountSelected.value === '__total__' ? null : accountSelected.value, newPeriod)
}

// 3. 刷新账户数据（保留你原有的 refreshAccount）
const refreshAccount = () =>
  store.refreshAccount(
    null,
    currentPeriod.value,
    accountSelected.value === '__total__' ? null : accountSelected.value,
  )

// 4. 完整刷新账户；refreshAccount 已同时更新余额曲线
const refreshAccountAll = async () => {
  await refreshAccount()
}

// 收益曲线：带 period 刷新
const refreshProfitCurve = () =>
  store.refreshProfitCurve(toBotId(profitSelected.value), profitPeriod.value)

// 收益曲线周期切换
const onProfitPeriodChange = async (p) => {
  profitPeriod.value = p
  await refreshProfitCurve()
}

// =========================================================
// 定时器优化：降低轮询频率
// =========================================================
const startTimers = () => {
  stopTimers()

  // 主数据轮询间隔跟随「偏好-自动刷新」；0 表示关闭，仅手动刷新
  if (pollMs.value > 0) {
    timer = setInterval(async () => {
      await refreshAccountAll()
      // 仅当用户停留在非 ALL 档位时才轮询刷新
      if (profitPeriod.value !== 'ALL') {
        await refreshProfitCurve()
      }
    }, pollMs.value)
  }

  // 2) 持仓数量、平仓数量：这些数据不需要高频看，改为 5 分钟刷新一次
  historyTimer = setInterval(async () => {
    await store.refresh(null)
    await store.refreshHistory(null)
  }, 300000)
}

const stopTimers = () => {
  if (timer) { clearInterval(timer); timer = null }
  if (historyTimer) { clearInterval(historyTimer); historyTimer = null }
}

const loadBotList = async (force = false) => {
  await botStore.fetchBots({ force })
}

// 两个下拉框各自的 change 回调
const onAccountChange = async () => {
  // 切换交易所账户时，重新拉取数据（使用当前选中的周期）
  await refreshAccountAll()
}

const onProfitChange = async () => {
  await refreshProfitCurve()
}

onMounted(async () => {
  await loadBotList()
  await refreshAccountAll() // 初始化时加载账户和曲线
  await refreshProfitCurve()
  await store.refresh(null)
  await store.refreshHistory(null)
  startTimers()
})

// 偏好里的刷新间隔变更时即时生效
watch(pollMs, () => startTimers())

onUnmounted(stopTimers)
onDeactivated(stopTimers)

onActivated(async () => {
  await loadBotList()
  await refreshAccountAll() // 重新激活时加载账户和曲线
  await refreshProfitCurve()
  await store.refresh(null)
  await store.refreshHistory(null)
  startTimers()
})

watch(modeStore.mode, async () => {
  await loadBotList(true)
  // 如果当前选中的交易所账户在新列表里不存在了，才重置
  const isValidAccount = accountSelected.value === '__total__'
    || exchanges.value.some(account => account.value === accountSelected.value)
  if (!isValidAccount) accountSelected.value = '__total__'

  const isValidProfit = profitSelected.value === '__total__'
    || botList.value.some(b => b.id === profitSelected.value)
  if (!isValidProfit) profitSelected.value = '__total__'

  await Promise.all([
    refreshAccountAll(),
    refreshProfitCurve(),
    store.refresh(null),
    store.refreshHistory(null),
  ])
})
</script>

<style scoped>
.dashboard-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.jump-card {
  cursor: pointer;
  border-radius: 12px;
  transition: transform 0.2s;
}
.jump-card:hover {
  transform: translateY(-2px);
}

.jump-inner {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.jump-title {
  color: var(--el-text-color-secondary);
  font-size: 13px;
  margin-bottom: 6px;
}

.jump-value {
  font-size: 24px;
  font-weight: 700;
  color: var(--text-main, #303133);
}

.jump-arrow {
  font-size: 20px;
  color: var(--el-text-color-placeholder);
}
</style>