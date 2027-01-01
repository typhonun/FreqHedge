// ══════════════════════════════════════════════════════════════
// 保存编排（自 BotConfig.vue 外提，P1-4B）
// 含：buildPayload/buildHedgePayloads 构造、快照与变更检测、校验、
// 对冲双机器人保存、saveAndRestart、实时同步 syncConfig、
// 选币模式确认（handleScannerConfirm/handleHedgeConfirm/removePair）、
// 详情加载解析 loadBotDetail、复制/保存并启动、离页守卫辅助。
// payload 字段与后端 bots.py 的校验契约（_validate_grid_capital/
// _validate_pair_direction_unique）保持字段级对齐，逻辑一字不动。
// ══════════════════════════════════════════════════════════════
import axios from 'axios'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ref } from 'vue'

import { BOT_DEFAULTS, RISK_DEFAULTS } from '@/config/botDefaults.js'
import { logger } from '@/utils/logger'

const API = ''

export function parseCfg(v) {
  if (!v) return null
  if (typeof v === 'string') {
    try {
      return JSON.parse(v)
    } catch {
      return null
    }
  }
  return v
}

export function deepMerge(target, source) {
  if (!source || typeof source !== 'object') return target
  for (const key of Object.keys(source)) {
    const sv = source[key]
    const tv = target[key]
    if (sv && typeof sv === 'object' && !Array.isArray(sv) && tv && typeof tv === 'object' && !Array.isArray(tv)) {
      deepMerge(tv, sv)
    } else {
      target[key] = sv
    }
  }
  return target
}

export function stableStringify(obj) {
  if (obj === null || typeof obj !== 'object') return JSON.stringify(obj)
  if (Array.isArray(obj)) return `[${obj.map(stableStringify).join(',')}]`
  const keys = Object.keys(obj).sort()
  return `{${keys.map(k => `${JSON.stringify(k)}:${stableStringify(obj[k])}`).join(',')}}`
}

/**
 * 创建保存编排。deps 注入（均为 getter 或 ref，确保读到最新值）：
 * - botId, isCopy, copyFromId, isEdit: ComputedRef
 * - strategyType: ComputedRef<string>；strategyDef: ComputedRef<def>
 * - botBaseInfo, botRisk: Ref；strategyConfig: reactive 对象
 * - pairSelectMode, cachedScannerPairs, cachedHedgePairs, manualPairs: Ref
 * - getExchangeAccount: (id) => account|null；isDryRun: ComputedRef<boolean>
 * - isHedgeMode, isScannerMode, scannerFilters, scannerAccumulate: ComputedRef
 * - isSinglePair: ComputedRef<boolean>；minGridCapital: Ref<number>
 * - isDraft, loaded, loadedDryRun: Ref；botStatus, hasOpenPositions: Ref
 * - sideFields: reactive；defaultRsiLimit/J/EntryRsi: (dir)=>number
 * - normalizeLeverage, normalizeTradingMode: (v[,mode])=>any
 * - exchangeAccounts: ComputedRef<account[]> ；DRY_RUN_VALUE: string
 * - scannerVisible, hedgeScannerVisible: Ref<boolean>
 * - createBot, updateBot: (payload)=>Promise；fetchBots: ()=>Promise
 * - router, route: 路由对象
 * - syncing 外部状态由本模块持有并返回
 */
export function useBotSaveFlow(deps) {
  const {
    botId,
    isCopy,
    copyFromId,
    isEdit,
    strategyType,
    strategyDef,
    botBaseInfo,
    botRisk,
    strategyConfig,
    pairSelectMode,
    cachedScannerPairs,
    cachedHedgePairs,
    manualPairs,
    getExchangeAccount,
    isDryRun,
    isHedgeMode,
    isScannerMode,
    scannerFilters,
    scannerAccumulate,
    isSinglePair,
    minGridCapital,
    isDraft,
    loaded,
    loadedDryRun,
    botStatus,
    hasOpenPositions,
    sideFields,
    defaultRsiLimit,
    defaultJLimit,
    defaultEntryRsi,
    normalizeLeverage,
    normalizeTradingMode,
    exchangeAccounts,
    DRY_RUN_VALUE,
    scannerVisible,
    hedgeScannerVisible,
    createBot,
    updateBot,
    router,
    route,
  } = deps

  const syncing = ref(false)
  const savedPayload = ref(null)
  const skipLeaveGuard = ref(false)

  const buildPayload = () => {
    const dir = botBaseInfo.value.direction
    const dryRun = isDryRun.value

    const isGridScanner = ['scanner', 'hedge'].includes(pairSelectMode.value) && strategyType.value === 'grid'

    if (strategyType.value === 'dca') {
      if (!strategyConfig.pair_switch || typeof strategyConfig.pair_switch !== 'object') {
        strategyConfig.pair_switch = { mode: 'manual', dynamic_whitelist: false }
      }
      strategyConfig.pair_switch.mode = pairSelectMode.value
      if (pairSelectMode.value === 'scanner') {
        if (botBaseInfo.value.pair.length === 0) {
          strategyConfig.pair_switch.dynamic_whitelist = true
          if (!(Number(strategyConfig.pair_switch.dynamic_whitelist_interval_hours) > 0)) {
            strategyConfig.pair_switch.dynamic_whitelist_interval_hours = 2
          }
        }
        if (strategyConfig.loss_tp) strategyConfig.loss_tp.is_partial = false
        if (strategyConfig.tp) strategyConfig.tp.rebuy_enable = false
      }
    }

    if (strategyType.value === 'grid' && strategyConfig.grid) {
      const g = strategyConfig.grid
      const modes = ['classic', 'scalping', 'follow']
      let mode = String(g.grid_mode || '').toLowerCase()
      if (!modes.includes(mode)) {
        mode = Number(g.tp_per_grid_pct || 0) > 0 ? 'scalping' : 'classic'
      }
      g.grid_mode = mode
      if (mode === 'classic') {
        g.tp_per_grid_pct = 0
      } else if (!(Number(g.tp_per_grid_pct) > 0)) {
        g.tp_per_grid_pct = 0.5
      }
    }

    if (isGridScanner) {
      if (strategyConfig.grid) {
        strategyConfig.grid.scanner_enabled = true
        // 多因子/对冲均为扫描驱动白名单；非对冲多因子刷新间隔已内化为事件驱动，不再写 interval
        strategyConfig.grid.dynamic_whitelist = true
        if (strategyConfig.grid.close_swap_enabled === undefined) {
          strategyConfig.grid.close_swap_enabled = true
        }
        // 多因子（非对冲）定位「选对即开」：start_mode 字段保留但固定立即启动
        if (pairSelectMode.value !== 'hedge') {
          strategyConfig.grid.start_mode = 'immediate'
          // 后端空白名单启动校验要求 interval > 0；非对冲实际刷新间隔已内化，仅补合法占位值
          if (!(Number(strategyConfig.grid.dynamic_whitelist_interval_hours) > 0)) {
            strategyConfig.grid.dynamic_whitelist_interval_hours = 12
          }
        }
        strategyConfig.grid.lower_price = 0
        strategyConfig.grid.upper_price = 0
        if (!strategyConfig.grid.smart_range_mode) {
          strategyConfig.grid.smart_range_mode = 'moderate'
        }
      }
    } else if (strategyConfig.grid) {
      strategyConfig.grid.scanner_enabled = false
      delete strategyConfig.grid.smart_range_mode
      strategyConfig.grid.dynamic_whitelist = false
      strategyConfig.grid.dynamic_whitelist_interval_hours = 0
      if (strategyConfig.grid.pair_tp_enabled) {
        strategyConfig.grid.pair_tp_enabled = false
      }
      if (strategyConfig.grid.total_margin_limit_enable) {
        strategyConfig.grid.total_margin_limit_enable = false
      }
    }

    if (strategyType.value === 'grid' && strategyConfig.grid) {
      const g = strategyConfig.grid
      const dir = String(botBaseInfo.value.direction || '').toLowerCase()
      const isScanner = pairSelectMode.value === 'scanner' && !isHedgeMode.value
      const cleanPinned = (raw) => {
        const seen = new Set()
        const cleaned = []
        for (const item of (Array.isArray(raw) ? raw : [])) {
          const name = typeof item === 'string' ? item : (item && item.name)
          if (name && !seen.has(name)) {
            seen.add(name)
            cleaned.push(name)
          }
        }
        const maxOpen = Math.max(1, Number(botBaseInfo.value.maxOpenTrades) || 1)
        return cleaned.slice(0, maxOpen)
      }
      const keepLong = isScanner && dir !== 'short'
      const keepShort = isScanner && dir !== 'long'
      if (keepLong) {
        g.pinned_pairs = cleanPinned(g.pinned_pairs)
      } else {
        delete g.pinned_pairs
      }
      if (keepShort) {
        g.pinned_pairs_short = cleanPinned(g.pinned_pairs_short)
      } else {
        delete g.pinned_pairs_short
      }
      // 多因子无手选常驻交易对：开关只在有常驻时可见，隐藏时统一关闭，避免残留 true 生效
      if (isScanner) {
        const hasPinned = (dir === 'short'
          ? (g.pinned_pairs_short || [])
          : (g.pinned_pairs || [])).length > 0
        if (!hasPinned) g.restart_after_all_tp = false
      }
    }

    if (pairSelectMode.value === 'hedge' && strategyConfig.grid) {
      strategyConfig.grid.dynamic_whitelist = true
      strategyConfig.grid.pair_tp_enabled = false
      strategyConfig.grid.total_margin_limit_enable = false
      // 旧配置迁移：合并止盈换币开关为 hedge_tp_switch
      if (strategyConfig.grid.hedge_tp_switch == null) {
        if (strategyConfig.grid.hedge_pair_tp_switch != null) {
          strategyConfig.grid.hedge_tp_switch = !!strategyConfig.grid.hedge_pair_tp_switch
        } else if (strategyConfig.grid.hedge_portfolio_tp_switch != null) {
          strategyConfig.grid.hedge_tp_switch = !!strategyConfig.grid.hedge_portfolio_tp_switch
        } else if (strategyConfig.grid.hedge_joint_switch != null) {
          strategyConfig.grid.hedge_tp_switch = !!strategyConfig.grid.hedge_joint_switch
        }
      }
      delete strategyConfig.grid.hedge_pair_tp_switch
      delete strategyConfig.grid.hedge_portfolio_tp_switch
      delete strategyConfig.grid.hedge_joint_switch
      if (strategyConfig.grid.hedge_tp_switch == null) {
        strategyConfig.grid.hedge_tp_switch = true
      }
    }

    if (strategyConfig.grid && pairSelectMode.value !== 'hedge') {
      strategyConfig.grid.hedge_mode = false
      delete strategyConfig.grid.hedge_side
      delete strategyConfig.grid.hedge_group
      delete strategyConfig.grid.hedge_peer_id
      delete strategyConfig.grid.hedge_joint_switch
      delete strategyConfig.grid.hedge_tp_switch
      delete strategyConfig.grid.hedge_pair_tp_enabled
      delete strategyConfig.grid.hedge_pair_tp_mode
      delete strategyConfig.grid.hedge_pair_tp_ratio
      delete strategyConfig.grid.hedge_pair_tp_amount
      delete strategyConfig.grid.hedge_pair_tp_switch
      delete strategyConfig.grid.hedge_portfolio_tp_enabled
      delete strategyConfig.grid.hedge_portfolio_tp_mode
      delete strategyConfig.grid.hedge_portfolio_tp_ratio
      delete strategyConfig.grid.hedge_portfolio_tp_amount
      delete strategyConfig.grid.hedge_portfolio_tp_switch
      delete strategyConfig.grid.hedge_swap_min_score_gain
      delete strategyConfig.grid.hedge_optimal_min_score
      delete strategyConfig.grid.hedge_leg_max_float_loss_ratio
      delete strategyConfig.grid.hedge_leg_max_margin_ratio
      delete strategyConfig.grid.hedge_adverse_max_hold_hours
      delete strategyConfig.grid.hedge_naked_leg_max_minutes
      delete strategyConfig.grid.hedge_naked_remove_on_timeout
      delete strategyConfig.grid.hedge_net_exposure_band
      delete strategyConfig.grid.hedge_portfolio_sl_enabled
      delete strategyConfig.grid.hedge_portfolio_sl_mode
      delete strategyConfig.grid.hedge_portfolio_sl_ratio
      delete strategyConfig.grid.hedge_portfolio_sl_amount
    }

    let stakeAmount = Number(botBaseInfo.value.stakeAmount) || 0
    if (strategyType.value === 'grid') {
      const grid = strategyConfig.grid || {}
      const gridCount = Math.max(1, Number(grid.grid_count) || 20)
      const capital = Number(botBaseInfo.value.capital) || 0
      const pairCount = isGridScanner
        ? Math.max(1, Number(botBaseInfo.value.maxOpenTrades) || 1)
        : 1
      const capitalPerPair = capital / pairCount
      const computed = capitalPerPair / gridCount
      stakeAmount = Number.isFinite(computed) && computed > 0
        ? computed
        : (Number.isFinite(stakeAmount) && stakeAmount > 0 ? stakeAmount : 1)
    } else if (!Number.isFinite(stakeAmount) || stakeAmount <= 0) {
      stakeAmount = 1
    }

    const maxOpenTrades = Math.max(1, Number(botBaseInfo.value.maxOpenTrades) || 1)

    const capitalNum = Number(botBaseInfo.value.capital)
    const capital = Number.isFinite(capitalNum) && capitalNum > 0 ? capitalNum : 0

    const common = {
      name: botBaseInfo.value.name,
      pair: (botBaseInfo.value.pair || []).map(p => typeof p === 'string' ? p : p.name),
      capital,
      stakeAmount,
      leverage: normalizeLeverage(botBaseInfo.value.leverage, botBaseInfo.value.tradingMode),
      maxOpenTrades,
      dryRun,
      enableLong: dir === 'long' || dir === 'both',
      enableShort: dir === 'short' || dir === 'both',
      hedgeMode: botBaseInfo.value.hedgeMode ?? true,
      exchangeAccountId: botBaseInfo.value.exchangeAccountId || null,
      // 密钥不再经前端传输：后端按 exchangeAccountId 从账户地址簿解析快照
      exchangeAccount: null,
      tradingMode: botBaseInfo.value.tradingMode,
      marginMode: botBaseInfo.value.marginMode,
      strategyType: strategyType.value,
      pairSelectionMode: pairSelectMode.value === 'hedge'
        ? 'hedge'
        : (isScannerMode.value ? 'scanner' : 'manual'),
    }

    return {
      base: common,
      risk: botRisk.value,
      [strategyDef.value.configKey]: strategyConfig,
    }
  }

  const buildHedgePayloads = () => {
    if (!isHedgeMode.value) return null
    const tpl = JSON.parse(JSON.stringify(buildPayload()))
    const grid = tpl?.gridConfig?.grid
    if (!grid) return null

    const group = String(botBaseInfo.value.name || '').trim() || 'hedge'
    const pairNames = (botBaseInfo.value.pair || [])
      .map((item) => (item && typeof item === 'object' ? item.name : item))
      .filter(Boolean)
    const halfCapital = (Number(botBaseInfo.value.capital) || 0) / 2
    const gridCount = Math.max(1, Number(grid.grid_count) || 20)
    const maxPairs = Math.max(1, Number(botBaseInfo.value.maxOpenTrades) || 1)
    const ownSide = grid.hedge_side === 'short' ? 'short' : 'long'
    const stopVal = ownSide === 'short' ? !!grid.stop_above_upper : !!grid.stop_below_lower
    const peerId = isCopy.value ? null : (grid.hedge_peer_id ?? null)

    const mk = (side) => {
      const p = JSON.parse(JSON.stringify(tpl))
      const g = p.gridConfig.grid
      p.base.name = `${group}-${side === 'long' ? '多' : '空'}`
      p.base.pair = [...pairNames]
      p.base.capital = halfCapital
      p.base.stakeAmount = halfCapital / gridCount / maxPairs
      p.base.maxOpenTrades = maxPairs
      p.base.enableLong = side === 'long'
      p.base.enableShort = side === 'short'
      p.base.pairSelectionMode = 'hedge'
      g.hedge_mode = true
      g.hedge_side = side
      g.hedge_group = group
      g.hedge_peer_id = peerId
      g.dynamic_whitelist = true
      g.pair_tp_enabled = false
      g.total_margin_limit_enable = false
      if (g.hedge_tp_switch == null) {
        if (g.hedge_pair_tp_switch != null) g.hedge_tp_switch = !!g.hedge_pair_tp_switch
        else if (g.hedge_portfolio_tp_switch != null) g.hedge_tp_switch = !!g.hedge_portfolio_tp_switch
        else if (g.hedge_joint_switch != null) g.hedge_tp_switch = !!g.hedge_joint_switch
      }
      delete g.hedge_pair_tp_switch
      delete g.hedge_portfolio_tp_switch
      delete g.hedge_joint_switch
      delete g.hedge_naked_remove_on_timeout
      if (g.hedge_tp_switch == null) g.hedge_tp_switch = true
      if (g.scanner_accumulate == null) g.scanner_accumulate = false
      if (g.hedge_optimal_min_score == null) g.hedge_optimal_min_score = 65
      if (g.hedge_leg_max_float_loss_ratio == null) g.hedge_leg_max_float_loss_ratio = 15.0
      if (g.hedge_leg_max_margin_ratio == null) g.hedge_leg_max_margin_ratio = 60.0
      if (g.hedge_adverse_max_hold_hours == null) g.hedge_adverse_max_hold_hours = 48.0
      if (g.hedge_naked_leg_max_minutes == null) g.hedge_naked_leg_max_minutes = 120
      if (g.hedge_net_exposure_band == null) g.hedge_net_exposure_band = 0.5
      if (g.hedge_portfolio_sl_enabled == null) g.hedge_portfolio_sl_enabled = false
      if (!g.hedge_portfolio_sl_mode) g.hedge_portfolio_sl_mode = 'ratio'
      if (g.hedge_portfolio_sl_ratio == null) g.hedge_portfolio_sl_ratio = 8.0
      if (g.hedge_portfolio_sl_amount == null) g.hedge_portfolio_sl_amount = 80
      g.smart_range_mode = g.smart_range_mode || 'moderate'
      g.lower_price = 0
      g.upper_price = 0
      if (side === 'long') {
        g.stop_below_lower = stopVal
        g.stop_above_upper = false
      } else {
        g.stop_above_upper = stopVal
        g.stop_below_lower = false
      }
      return { side, data: p }
    }
    return [mk('long'), mk('short')]
  }

  const currentPayloadSnapshot = () => {
    if (isHedgeMode.value) {
      const items = buildHedgePayloads()
      if (!items) return null

      const peerId = Number(strategyConfig.grid?.hedge_peer_id) || null
      const ownSide = strategyConfig.grid?.hedge_side || 'long'
      const ownId = Number(botId.value) || null
      items.forEach((item) => {
        item.botId = item.side === ownSide ? ownId : peerId
      })
      return { hedge: true, items }
    }
    return buildPayload()
  }

  const updateSnapshot = () => {
    try {
      const snap = currentPayloadSnapshot()
      savedPayload.value = JSON.parse(JSON.stringify(snap))
    } catch (e) {
      logger.warn('[updateSnapshot] failed', e)
      savedPayload.value = null
    }
  }

  const hasChanges = () => {
    if (!savedPayload.value) return true
    try {
      return stableStringify(currentPayloadSnapshot()) !== stableStringify(savedPayload.value)
    } catch (e) {
      logger.warn('[hasChanges] failed', e)
      return true
    }
  }

  const validate = () => {
    if (!botBaseInfo.value.name) {
      ElMessage.warning('请输入机器人名称')
      return false
    }
    // 多因子 / 对冲（动态白名单）均允许空白名单启动，由扫描器逐步填充
    if (!botBaseInfo.value.pair?.length && !['scanner', 'hedge'].includes(pairSelectMode.value)) {
      ElMessage.warning('请至少选择一个交易对')
      return false
    }
    if (isSinglePair.value && botBaseInfo.value.pair.length !== 1) {
      ElMessage.warning(`${strategyDef.value.label} 只能选择 1 个交易对`)
      return false
    }
    if (isHedgeMode.value) {
      // 对冲支持多对：目标交易对数 = 最大对冲对数；选中数量超过时自动提升
      const maxPairs = Math.max(1, Number(botBaseInfo.value.maxOpenTrades) || 1)
      if (botBaseInfo.value.pair.length > maxPairs) {
        botBaseInfo.value.maxOpenTrades = botBaseInfo.value.pair.length
      }
      if (botBaseInfo.value.tradingMode !== 'futures') {
        ElMessage.warning('对冲模式仅支持合约交易（含做空）')
        return false
      }
    }
    if (botBaseInfo.value.capital == null || botBaseInfo.value.capital <= 0) {
      ElMessage.warning('机器人可用资金必须大于 0')
      return false
    }
    if (!botBaseInfo.value.stakeAmount || botBaseInfo.value.stakeAmount <= 0) {
      ElMessage.warning('单笔保证金必须大于 0')
      return false
    }
    if (!['spot', 'futures'].includes(botBaseInfo.value.tradingMode)) {
      ElMessage.warning('请选择交易模式')
      return false
    }
    if (botBaseInfo.value.tradingMode === 'futures'
        && !['cross', 'isolated'].includes(botBaseInfo.value.marginMode)) {
      ElMessage.warning('请选择持仓模式')
      return false
    }
    if (botBaseInfo.value.tradingMode === 'spot'
        && botBaseInfo.value.direction === 'short') {
      ElMessage.warning('现货模式不支持做空')
      return false
    }
    if (!botBaseInfo.value.leverage || botBaseInfo.value.leverage < 1) {
      ElMessage.warning('持仓杠杆至少为 1')
      return false
    }
    if (botBaseInfo.value.tradingMode === 'futures' && botBaseInfo.value.leverage > 100) {
      ElMessage.warning('合约模式杠杆不能超过 100x')
      return false
    }
    if (!botBaseInfo.value.maxOpenTrades || botBaseInfo.value.maxOpenTrades < 1) {
      ElMessage.warning('最大持仓数至少为 1')
      return false
    }
    if (
      strategyType.value === 'grid'
      && pairSelectMode.value === 'scanner'
      && !isHedgeMode.value
    ) {
      const checkPinned = (list) => {
        const count = Array.isArray(list) ? list.length : 0
        if (count > Number(botBaseInfo.value.maxOpenTrades)) {
          ElMessage.warning(`手选常驻交易对数量（${count}）不能超过最大持仓数（${botBaseInfo.value.maxOpenTrades}）`)
          return false
        }
        return true
      }
      if (!checkPinned(strategyConfig.grid?.pinned_pairs)) return false
      if (!checkPinned(strategyConfig.grid?.pinned_pairs_short)) return false
    }
    if (!['long', 'short', 'both'].includes(botBaseInfo.value.direction)) {
      ElMessage.warning('请选择方向')
      return false
    }
    if (strategyType.value === 'grid' && !isHedgeMode.value && botBaseInfo.value.direction === 'both') {
      ElMessage.warning('普通网格模式只能选择做多或做空')
      return false
    }

    if (strategyType.value === 'grid') {
      if (minGridCapital.value === 0) {
        ElMessage.warning('网格最低资金尚未计算完成，请稍等片刻再保存')
        return false
      }
      if (botBaseInfo.value.capital < minGridCapital.value) {
        ElMessage.warning(
          `资金过低！当前配置${isHedgeMode.value ? `对冲双机器人 × ${botBaseInfo.value.maxOpenTrades} 对` : `并发 ${pairSelectMode.value === 'scanner' ? botBaseInfo.value.maxOpenTrades : 1} 个网格`}，` +
          `最低需要 ${minGridCapital.value.toFixed(2)} USDT，否则极易产生无法平仓的尾仓。`
        )
        return false
      }
    }
    if (!isDryRun.value) {
      if (!botBaseInfo.value.exchangeAccountId) {
        ElMessage.warning('请选择交易所账户')
        return false
      }
      if (!getExchangeAccount(botBaseInfo.value.exchangeAccountId)) {
        ElMessage.warning('所选交易所账户不存在或已被删除，请重新选择')
        return false
      }
    }

    const capNum = Number(botBaseInfo.value.capital)
    if (!Number.isFinite(capNum) || capNum <= 0) {
      ElMessage.warning('机器人可用资金必须是大于 0 的数字')
      return false
    }

    if (strategyType.value !== 'grid') {
      const stakeNum = Number(botBaseInfo.value.stakeAmount)
      if (!Number.isFinite(stakeNum) || stakeNum <= 0) {
        ElMessage.warning('单笔保证金必须是大于 0 的数字')
        return false
      }
    }

    const mot = Number(botBaseInfo.value.maxOpenTrades)
    if (!Number.isInteger(mot) || mot < 1) {
      ElMessage.warning('最大持仓数必须是大于等于 1 的整数')
      return false
    }
    return true
  }

  const revertToSnapshot = async () => {
    if (isDraft.value) return
    if (!isEdit.value) return
    if (!savedPayload.value) return
    if (!hasChanges()) return
    try {
      if (savedPayload.value?.hedge) {
        for (const it of savedPayload.value.items || []) {
          if (it?.botId && it?.data) {
            await axios.put(`${API}/bots/${it.botId}`, it.data)
          }
        }
      } else {
        await axios.put(`${API}/bots/${botId.value}`, savedPayload.value)
      }
      logger.log('[leave] 已恢复到上次保存状态')
    } catch (e) {
      logger.warn('[leave] 恢复失败', e)
    }
  }

  const saveHedgeBots = async (saveFlow) => {
    const items = buildHedgePayloads()
    if (!items) {
      ElMessage.error('对冲配置构造失败')
      return false
    }
    const [longItem, shortItem] = items

    const startBot = (id) => {
      if (!id) return
      axios.post(`${API}/bots/${id}/start`).catch((e) => {
        logger.warn('[hedge] start 失败', e)
        ElMessage.warning({
          message: `机器人 ${id} 后台启动失败，请在列表页手动启动`,
          duration: 5000,
        })
      })
    }

    if (isEdit.value || isCopy.value) {
      const ownSide = strategyConfig.grid?.hedge_side || 'long'
      const ownItem = items.find(i => i.side === ownSide) || longItem
      const peerItem = items.find(i => i.side !== ownItem.side)
      const ownId = Number(botId.value)
      let peerId = isCopy.value ? null : Number(strategyConfig.grid?.hedge_peer_id || null)

      await updateBot(ownId, ownItem.data)

      if (peerItem) {
        if (peerId) {
          await updateBot(peerId, peerItem.data)
        } else {
          const created = await createBot(peerItem.data)
          peerId = created.id
        }
        ownItem.data.gridConfig.grid.hedge_peer_id = peerId
        peerItem.data.gridConfig.grid.hedge_peer_id = ownId
        await updateBot(peerId, peerItem.data)
        await updateBot(ownId, ownItem.data)
      }

      strategyConfig.grid.hedge_peer_id = peerId
      startBot(ownId)
      startBot(peerId)
      updateSnapshot()
    } else {
      const createdLong = await createBot(longItem.data)
      let createdShort
      try {
        createdShort = await createBot(shortItem.data)
      } catch (e) {
        ElMessage.error(
          `多头机器人已创建（ID ${createdLong.id}），空头机器人创建失败：` +
          `${e?.response?.data?.detail || e?.message || '未知错误'}，请检查机器人列表`
        )
        throw e
      }
      longItem.data.gridConfig.grid.hedge_peer_id = createdShort.id
      shortItem.data.gridConfig.grid.hedge_peer_id = createdLong.id
      await updateBot(createdLong.id, longItem.data)
      await updateBot(createdShort.id, shortItem.data)
      startBot(createdLong.id)
      startBot(createdShort.id)
    }

    isDraft.value = false
    updateSnapshot()
    if (saveFlow) saveFlow.saved.value = true
    return true
  }

  const saveAndRestart = async (saveFlow) => {
    if (!validate()) return false
    if (!hasChanges()) return true

    saveFlow.saving.value = true
    try {
      if (isHedgeMode.value) {
        return await saveHedgeBots(saveFlow)
      }
      const payload = buildPayload()
      let id
      if (isEdit.value) {
        await updateBot(botId.value, payload)
        id = botId.value
      } else {
        const bot = await createBot(payload)
        id = bot.id
      }

      isDraft.value = false

      axios.post(`${API}/bots/${id}/start`).catch((e) => {
        logger.warn('[saveAndRestart] start 失败', e)
        ElMessage.warning({
          message: '后台启动机器人失败，请在列表页手动启动',
          duration: 5000,
        })
      })

      updateSnapshot()
      saveFlow.saved.value = true
      return true
    } catch (e) {
      logger.error(e)
      const detail = e?.response?.data?.detail
      let msg = '保存失败'
      if (Array.isArray(detail)) {
        msg = detail
          .map(d => {
            const loc = Array.isArray(d.loc) ? d.loc.filter(x => x !== 'body').join('.') : ''
            return loc ? `${loc}: ${d.msg}` : d.msg
          })
          .join('；')
      } else if (typeof detail === 'string') {
        msg = detail
      } else if (e?.message) {
        msg = e.message
      }
      ElMessage.error({ message: msg, duration: 8000, showClose: true })
      return false
    } finally {
      saveFlow.saving.value = false
    }
  }

    const syncConfig = async ({ silent = true } = {}) => {
    if (!botId.value || !loaded.value) return false
    if (botBaseInfo.value.capital == null || Number(botBaseInfo.value.capital) <= 0) return false
    if (!isDryRun.value && !botBaseInfo.value.exchangeAccountId) return false

    // 基线未初始化（新建未保存走 createBot、编辑页首屏 loadBotDetail 未完成）时
    // 快照为空，buildPayload 的 scanner_target_* 将以 0 发出，导致后端 422。
    if (!savedPayload.value) return false

    if (strategyType.value === 'grid') {
      if (minGridCapital.value <= 0) {
        if (!silent) {
          ElMessage.warning('网格最低资金尚未计算完成，请稍等片刻再试')
        }
        return false
      }
      if (Number(botBaseInfo.value.capital) < minGridCapital.value) {
        logger.warn(
          `[syncConfig] 资金不足，未提交。capital=${botBaseInfo.value.capital}, min=${minGridCapital.value}`
        )
        return false
      }
    }

    try {
      syncing.value = true

      if (isHedgeMode.value) {
        const items = buildHedgePayloads()
        if (!items) return false
        const ownSide = strategyConfig.grid?.hedge_side || 'long'
        const own = items.find(i => i.side === ownSide) || items[0]
        const peer = items.find(i => i.side !== own.side)
        const peerId = Number(strategyConfig.grid?.hedge_peer_id) || null
        await axios.put(`${API}/bots/${botId.value}`, own.data)
        if (peer && peerId) {
          await axios.put(`${API}/bots/${peerId}`, peer.data)
        }
        return true
      }

      const payload = buildPayload()

      if (!Number.isFinite(Number(payload.base.stakeAmount)) || Number(payload.base.stakeAmount) <= 0) {
        return false
      }

      await axios.put(`${API}/bots/${botId.value}`, payload)
      return true
    } catch (e) {
      const detail = e?.response?.data?.detail
      let msg = '同步配置失败'
      if (Array.isArray(detail)) {
        msg = detail
          .map(d => {
            const loc = Array.isArray(d.loc) ? d.loc.filter(x => x !== 'body').join('.') : ''
            return loc ? `${loc}: ${d.msg}` : d.msg
          })
          .join('；')
      } else if (typeof detail === 'string') {
        msg = detail
      }
      logger.error('[syncConfig] failed:', msg, 'payload=', buildPayload(), 'diag=', { pairSelectMode: pairSelectMode.value, direction: botBaseInfo.value.direction })
      return false
    } finally {
      syncing.value = false
    }
  }

  const handleScannerConfirm = (selected, targets = {}, filters = {}) => {
    const newPairs = selected.map(s => ({ name: s.symbol, direction: s.direction }))

    // 多因子目标数量已改为系统内部派生，不再向前端/配置下发 scanner_target_long/short；
    // 方向由 enableLong/enableShort 控制，每轮新增/替换数量由系统自动计算。
    const volumeTopN = Math.min(2000, Math.max(0, Number(filters.volumeTopN ?? scannerFilters.value.volumeTopN)))
    const mcapTopN = Math.min(2000, Math.max(0, Number(filters.mcapTopN ?? scannerFilters.value.mcapTopN)))
    const optimalMinScore = Math.min(
      100,
      Math.max(0, Number(filters.optimalMinScore ?? scannerFilters.value.optimalMinScore ?? 55))
    )
    // 位置过滤参数对齐多空侧：做多只写做多上限，做空只写做空下限，双向都写
    const scanDir = String(botBaseInfo.value.direction || '').toLowerCase()
    const writeLongPos = scanDir !== 'short'
    const writeShortPos = scanDir !== 'long'
    if (strategyType.value === 'grid') {
      if (strategyConfig.grid) {
        strategyConfig.grid.scanner_volume_top_n = volumeTopN
        strategyConfig.grid.scanner_mcap_top_n = mcapTopN
        // 多因子面板隐藏最优/普通切换：固定普通批量累积（每轮最多 3 个达标候选）
        strategyConfig.grid.scanner_accumulate = false
        strategyConfig.grid.scanner_optimal_min_score = optimalMinScore
        strategyConfig.grid.scanner_min_atr_pct = Math.max(0, Number(filters.minAtrPct ?? 3) || 0)
        strategyConfig.grid.scanner_max_hurst = Number(filters.maxHurst ?? 0.65) || 0
        strategyConfig.grid.scanner_max_adx = Math.max(0, Number(filters.maxAdx ?? 0) || 0)
        strategyConfig.grid.scanner_daily_trend_enable = Boolean(filters.dailyTrendEnable)
        strategyConfig.grid.scanner_daily_ema_fast = 20
        strategyConfig.grid.scanner_daily_ema_mid = 50
        strategyConfig.grid.scanner_daily_ema_slow = 200
        if (writeLongPos) {
          strategyConfig.grid.entry_max_range_pos_long = Math.min(1, Math.max(0, Number(filters.entryMaxRangePosLong ?? 0.85) || 0))
        }
        if (writeShortPos) {
          strategyConfig.grid.entry_min_range_pos_short = Math.min(1, Math.max(0, Number(filters.entryMinRangePosShort ?? 0.15) || 0))
        }
        strategyConfig.grid.scanner_per_round_batch = Math.max(0, Number(filters.perRoundBatch ?? 0) || 0)
        strategyConfig.grid.dynamic_whitelist_interval_hours = Math.max(0, Math.min(24, Math.round(Number(filters.dynamicWhitelistIntervalHours ?? strategyConfig.grid.dynamic_whitelist_interval_hours ?? 2) || 0)))
        strategyConfig.grid.scanner_swap_min_score_gain = Math.max(0, Number(filters.swapMinScoreGain ?? strategyConfig.grid.scanner_swap_min_score_gain ?? 5) || 0)
        strategyConfig.grid.scanner_evict_stale_rounds = Math.max(0, Math.round(Number(filters.evictStaleRounds ?? 2) || 0))
        strategyConfig.grid.scanner_evict_hysteresis = Math.max(0, Number(filters.evictHysteresis ?? 5) || 0)
      }
    } else {
      if (!strategyConfig.pair_switch || typeof strategyConfig.pair_switch !== 'object') {
        strategyConfig.pair_switch = { mode: 'manual', dynamic_whitelist: false }
      }
      strategyConfig.pair_switch.scanner_volume_top_n = volumeTopN
      strategyConfig.pair_switch.scanner_mcap_top_n = mcapTopN
      // 多因子面板隐藏最优/普通切换：固定普通批量累积（每轮最多 3 个达标候选）
      strategyConfig.pair_switch.scanner_accumulate = false
      strategyConfig.pair_switch.scanner_optimal_min_score = optimalMinScore
      strategyConfig.pair_switch.scanner_min_atr_pct = Math.max(0, Number(filters.minAtrPct ?? 3) || 0)
      strategyConfig.pair_switch.scanner_max_hurst = Number(filters.maxHurst ?? 0.65) || 0
      strategyConfig.pair_switch.scanner_max_adx = Math.max(0, Number(filters.maxAdx ?? 0) || 0)
      strategyConfig.pair_switch.scanner_daily_trend_enable = Boolean(filters.dailyTrendEnable)
      strategyConfig.pair_switch.scanner_daily_ema_fast = 20
      strategyConfig.pair_switch.scanner_daily_ema_mid = 50
      strategyConfig.pair_switch.scanner_daily_ema_slow = 200
      if (writeLongPos) {
        strategyConfig.pair_switch.entry_max_range_pos_long = Math.min(1, Math.max(0, Number(filters.entryMaxRangePosLong ?? 0.85) || 0))
      }
      if (writeShortPos) {
        strategyConfig.pair_switch.entry_min_range_pos_short = Math.min(1, Math.max(0, Number(filters.entryMinRangePosShort ?? 0.15) || 0))
      }
      strategyConfig.pair_switch.scanner_per_round_batch = Math.max(0, Number(filters.perRoundBatch ?? 0) || 0)
      strategyConfig.pair_switch.dynamic_whitelist_interval_hours = Math.max(0, Math.min(24, Math.round(Number(filters.dynamicWhitelistIntervalHours ?? strategyConfig.pair_switch.dynamic_whitelist_interval_hours ?? 2) || 0)))
      strategyConfig.pair_switch.scanner_swap_min_score_gain = Math.max(0, Number(filters.swapMinScoreGain ?? strategyConfig.pair_switch.scanner_swap_min_score_gain ?? 5) || 0)
      strategyConfig.pair_switch.scanner_evict_stale_rounds = Math.max(0, Math.round(Number(filters.evictStaleRounds ?? 2) || 0))
      strategyConfig.pair_switch.scanner_evict_hysteresis = Math.max(0, Number(filters.evictHysteresis ?? 5) || 0)
    }
    if (pairSelectMode.value !== 'scanner') {
      if (Array.isArray(botBaseInfo.value.pair)) {
        manualPairs.value = botBaseInfo.value.pair.map(p => typeof p === 'string' ? p : p.name)
      }
      pairSelectMode.value = 'scanner'
    }
    botBaseInfo.value.pair = newPairs
    cachedScannerPairs.value = JSON.parse(JSON.stringify(newPairs))

    const mot = Number(botBaseInfo.value.maxOpenTrades)
    if (!Number.isInteger(mot) || mot < 1) {
      botBaseInfo.value.maxOpenTrades = Math.max(1, Number(BOT_DEFAULTS.maxOpenTrades) || 1)
    }

    if (strategyType.value !== 'grid') {
      if (targets.long > 0 && targets.short > 0) botBaseInfo.value.direction = 'both'
      else if (targets.short > 0) botBaseInfo.value.direction = 'short'
      else botBaseInfo.value.direction = 'long'
    } else if (botBaseInfo.value.direction === 'both') {
      botBaseInfo.value.direction = 'long'
    }

    scannerVisible.value = false
  }

  const handleHedgeConfirm = (rows, filters = {}) => {
    const selected = Array.isArray(rows) ? rows : (rows ? [rows] : [])
    const newPairs = selected
      .map((row) => (row && (row.symbol || row.name)) || '')
      .filter(Boolean)
      .map((symbol) => ({ name: symbol, direction: 'HEDGE' }))
    const targetCount = Math.max(1, Number(filters.targetCount ?? botBaseInfo.value.maxOpenTrades) || 1)
    if (!newPairs.length && targetCount < 1) return

    cachedHedgePairs.value = JSON.parse(JSON.stringify(newPairs))
    if (strategyConfig.grid) {
      strategyConfig.grid.scanner_volume_top_n = Math.min(
        2000, Math.max(0, Number(filters.volumeTopN ?? scannerFilters.value.volumeTopN))
      )
      strategyConfig.grid.scanner_mcap_top_n = Math.min(
        2000, Math.max(0, Number(filters.mcapTopN ?? scannerFilters.value.mcapTopN))
      )
      strategyConfig.grid.scanner_accumulate = Boolean(filters.accumulate)
      strategyConfig.grid.hedge_optimal_min_score = Math.min(
        100, Math.max(0, Number(filters.optimalMinScore ?? 65))
      )
    }

    if (pairSelectMode.value !== 'hedge') {
      if (Array.isArray(botBaseInfo.value.pair)) {
        manualPairs.value = botBaseInfo.value.pair.map(p => typeof p === 'string' ? p : p.name)
      }
      pairSelectMode.value = 'hedge'
    }
    botBaseInfo.value.pair = newPairs
    // 目标交易对数 / 多选数量与最大对冲对数统一：自动提升到至少选中/目标数量
    botBaseInfo.value.maxOpenTrades = Math.max(
      1,
      Number(botBaseInfo.value.maxOpenTrades) || 1,
      targetCount,
      newPairs.length,
    )
    botBaseInfo.value.direction = 'both'
    if (botBaseInfo.value.tradingMode === 'spot') {
      botBaseInfo.value.tradingMode = 'futures'
    }
    hedgeScannerVisible.value = false
  }

  const removePair = (name) => {
    botBaseInfo.value.pair = botBaseInfo.value.pair.filter(p => p.name !== name)
    const snapshot = JSON.parse(JSON.stringify(botBaseInfo.value.pair || []))
    if (pairSelectMode.value === 'hedge') {
      cachedHedgePairs.value = snapshot
    } else if (pairSelectMode.value === 'scanner') {
      cachedScannerPairs.value = snapshot
    }
  }

  const loadBotDetail = async () => {
    const sourceId = isCopy.value ? copyFromId.value : botId.value
    if (!sourceId) return

    try {
      const { data } = await axios.get(`${API}/bots/${sourceId}`)

      botStatus.value = data.status || 'stopped'

      if (!isCopy.value) {
        const realType = data.strategyType || 'dca'
        if (realType !== strategyType.value) {
          logger.warn(
            `[loadBotDetail] strategyType 不一致：URL=${strategyType.value}, DB=${realType}，强制刷新`
          )
          router.replace({
            name: route.name,
            params: route.params,
            query: { ...route.query, strategyType: realType },
          }).finally(() => {
            window.location.reload()
          })
          return
        }
      }

      if (isCopy.value) {
        try {
          const { data: cur } = await axios.get(`${API}/bots/${botId.value}`)
          isDraft.value = cur.status === 'draft'
        } catch {
          isDraft.value = true
        }
      } else {
        isDraft.value = data.status === 'draft'
      }

      const isDryRunFromData = data.dryRun !== undefined
        ? !!data.dryRun
        : !data.exchangeAccountId
      loadedDryRun.value = isDryRunFromData

      if (isEdit.value && botStatus.value === 'running') {
        try {
          const posRes = await axios.get(`${API}/chart/bot-positions/${sourceId}`, {
            params: { dry_run: isDryRunFromData },
          })
          const positions = posRes.data || []
          hasOpenPositions.value = positions.length > 0
        } catch (e) {
          logger.warn('获取持仓状态失败', e)
          hasOpenPositions.value = false
        }
      }

      const modeAccounts = exchangeAccounts.value
      const accountId = isDryRunFromData
        ? (
          modeAccounts.some(account => account.id === data.exchangeAccountId)
            ? data.exchangeAccountId
            : (modeAccounts[0]?.id || DRY_RUN_VALUE)
        )
        : (data.exchangeAccountId || modeAccounts[0]?.id || null)

      const persistedGridConfig = parseCfg(data.gridConfig)
      const persistedDcaScanner = strategyType.value === 'dca' &&
        [parseCfg(data.longConfig), parseCfg(data.shortConfig)]
          .some(c => c?.pair_switch?.mode === 'scanner')
      const persistedScannerMode =
        (strategyType.value === 'grid' && !!persistedGridConfig?.grid?.smart_range_mode) ||
        persistedDcaScanner
      const persistedGridHedge =
        strategyType.value === 'grid' && !!persistedGridConfig?.grid?.hedge_mode

      const dir = (() => {
        const l = !!data.enableLong
        const s = !!data.enableShort
        if (l && s) return strategyType.value === 'grid' && !persistedGridHedge ? 'long' : 'both'
        if (s) return 'short'
        return 'long'
      })()

      botBaseInfo.value = {
        name: isCopy.value ? '' : data.name,
        pair: (Array.isArray(data.pair) ? data.pair : (data.pair ? [data.pair] : [])).map(p => ({
          name: typeof p === 'string' ? p : p.name,
          direction: dir === 'short' ? 'SHORT' : 'LONG'
        })),
        capital: (!isDryRunFromData && (data.status === 'draft' || isCopy.value))
          ? null
          : (data.capital ?? BOT_DEFAULTS.capital),
        stakeAmount: data.stakeAmount ?? BOT_DEFAULTS.stakeAmount,
        leverage: normalizeLeverage(data.leverage, data.tradingMode),
        maxOpenTrades: strategyType.value === 'grid' && !persistedScannerMode
          ? 1
          : (data.maxOpenTrades ?? BOT_DEFAULTS.maxOpenTrades),
        direction: dir,
        exchangeAccountId: accountId,
        tradingMode: normalizeTradingMode(data.tradingMode ?? BOT_DEFAULTS.tradingMode),
        marginMode: data.marginMode ?? BOT_DEFAULTS.marginMode,
        hedgeMode: data.hedgeMode ?? true,
      }

      const rawPairs = Array.isArray(data.pair) ? data.pair : (data.pair ? [data.pair] : []);
      if (persistedGridHedge) {
        pairSelectMode.value = 'hedge'
        botBaseInfo.value.pair = rawPairs.map(p => ({
          name: typeof p === 'string' ? p : p.name,
          direction: 'HEDGE'
        }))
        botBaseInfo.value.direction = 'both'
        botBaseInfo.value.maxOpenTrades = Math.max(1, Number(data.maxOpenTrades) || 1)
        if (botBaseInfo.value.tradingMode === 'spot') {
          botBaseInfo.value.tradingMode = 'futures'
        }
        cachedHedgePairs.value = JSON.parse(JSON.stringify(botBaseInfo.value.pair))
        if (!isCopy.value) {
          const origName = String(data.name || '').replace(/-多$|-空$/, '') || 'hedge'
          botBaseInfo.value.name = origName
        }
        const singleCapital = Number(data.capital) || 0
        if (singleCapital > 0) {
          botBaseInfo.value.capital = singleCapital * 2
        }
      } else if (
        (rawPairs.length > 0 && typeof rawPairs[0] === 'object' && rawPairs[0].direction)
        || persistedScannerMode
      ) {
        pairSelectMode.value = 'scanner'
        cachedScannerPairs.value = JSON.parse(JSON.stringify(botBaseInfo.value.pair))
      } else {
        pairSelectMode.value = 'manual'
        manualPairs.value = Array.isArray(data.pair) ? data.pair.map(p => typeof p === 'string' ? p : p.name) : []
        botBaseInfo.value.pair = [...manualPairs.value]
      }

      botRisk.value = Object.fromEntries(
        Object.keys(RISK_DEFAULTS).map((key) => [
          key,
          data[key] ?? RISK_DEFAULTS[key],
        ])
      )

      const configDir = dir === 'both' ? 'long' : dir
      const raw = strategyDef.value.unwrap(data, configDir)
      if (raw) {
        deepMerge(strategyConfig, raw)
      }

      if (isCopy.value && strategyConfig.grid?.hedge_mode) {
        strategyConfig.grid.hedge_peer_id = null
        strategyConfig.grid.hedge_group = ''
      }

      if (strategyType.value === 'dca') {
        const longCfg = parseCfg(data.longConfig)
        const shortCfg = parseCfg(data.shortConfig)

        let cfgToLoad = null
        if (configDir === 'short' && shortCfg && shortCfg.entry) cfgToLoad = shortCfg
        else if (configDir === 'long' && longCfg && longCfg.entry) cfgToLoad = longCfg
        else if (longCfg && longCfg.entry) cfgToLoad = longCfg

        const dcaLevelCount = (strategyConfig.dca?.levels || []).length

        if (cfgToLoad && cfgToLoad.entry) {
          sideFields[configDir].entryRsiValue =
            cfgToLoad.entry?.rsi?.value ?? defaultEntryRsi(configDir)

          const cfgLevels = cfgToLoad.dca?.levels || []
          sideFields[configDir].dcaLevels = Array.from({ length: dcaLevelCount }, (_, i) => ({
            rsi_limit: cfgLevels[i]?.rsi_limit ?? defaultRsiLimit(configDir),
            j_limit: cfgLevels[i]?.j_limit ?? defaultJLimit(configDir),
          }))
        } else {
          sideFields[configDir].entryRsiValue = defaultEntryRsi(configDir)
          sideFields[configDir].dcaLevels = Array.from({ length: dcaLevelCount }, () => ({
            rsi_limit: defaultRsiLimit(configDir),
            j_limit: defaultJLimit(configDir),
          }))
        }

        const otherDir = configDir === 'long' ? 'short' : 'long'
        sideFields[otherDir].entryRsiValue = defaultEntryRsi(otherDir)
        sideFields[otherDir].dcaLevels = Array.from({ length: dcaLevelCount }, () => ({
          rsi_limit: defaultRsiLimit(otherDir),
          j_limit: defaultJLimit(otherDir),
        }))

        strategyConfig.side = configDir
      }

      if (!isCopy.value) {
        updateSnapshot()
      }
    } catch (e) {
      // 401 由全局拦截器统一跳登录，这里不再弹错（避免显示 Not authenticated）。
      if (e?.response?.status === 401) return
      logger.error(e)
      ElMessage.error('加载机器人配置失败')
      router.push({ name: 'BotList' })
    }
  }

  const handleSaveAndStart = async (ctx) => {
    if (!validate()) return

    if (isCopy.value) {
      ctx.saving.value = true
      try {
        if (isHedgeMode.value) {
          const ok = await saveHedgeBots(ctx)
          if (!ok) return
        } else {
          const payload = buildPayload()
          await updateBot(botId.value, payload)
          isDraft.value = false
          axios.post(`${API}/bots/${botId.value}/start`).catch((e) => {
            logger.warn('[copy] start 失败', e)
          })
        }
        ElMessage.success('复制成功')
        router.push({ name: 'BotList' })
      } catch (e) {
        logger.error(e)
        ElMessage.error(e?.response?.data?.detail || e?.message || '复制失败')
      } finally {
        ctx.saving.value = false
      }
      return
    }

    if (!hasChanges()) {
      ElMessage.info({
        message: '配置无变更，无需重启',
        duration: 3000,
        showClose: true,
      })
      return
    }

    if (ctx.backtesting?.value) {
      try {
        await ElMessageBox.confirm(
          '回测正在进行中。保存会更新机器人参数，但不影响正在跑的回测（回测用的是启动瞬间的快照）。是否继续？',
          '提示',
          { type: 'warning' }
        )
      } catch {
        return
      }
    }

    const success = await saveAndRestart(ctx)
    if (!success) return

    ElMessage.success(isEdit.value ? '已保存并重启' : '已保存并启动')
    router.push({ name: 'BotList' })
  }

  const discardDraftIfNeeded = async () => {
    if (!isDraft.value) return
    if (!botId.value) return
    try {
      await axios.delete(`${API}/bots/${botId.value}/draft`)
      logger.log('[leave] 已清理草稿', botId.value)
    } catch (e) {
      logger.warn('[leave] 清理草稿失败', e)
    }
  }

  const goBack = async () => {
    skipLeaveGuard.value = true
    try {
      await router.push({ name: 'BotList' })
    } catch (e) {
      skipLeaveGuard.value = false
      logger.warn('[goBack] 返回机器人列表失败', e)
    }
  }

  const onTimeframeChange = async (newTf, currentTimeframe) => {
    const oldTf = currentTimeframe
    if (!newTf || oldTf === newTf) return

    try {
      await ElMessageBox.confirm(
        `K 线周期将从 ${oldTf} 切换到 ${newTf}。\n\n` +
          `主周期变化后必须重新下载 ${newTf} 数据，回测才能正常运行。\n\n` +
          `是否确认切换？`,
        '请重新下载数据',
        {
          type: 'warning',
          confirmButtonText: '确认切换',
          cancelButtonText: '取消',
        }
      )
    } catch {
      return
    }

    return newTf
  }

  return {
    syncing,
    savedPayload,
    buildPayload,
    buildHedgePayloads,
    currentPayloadSnapshot,
    updateSnapshot,
    hasChanges,
    validate,
    revertToSnapshot,
    saveHedgeBots,
    saveAndRestart,
    syncConfig,
    handleScannerConfirm,
    handleHedgeConfirm,
    removePair,
    loadBotDetail,
    handleSaveAndStart,
    discardDraftIfNeeded,
    goBack,
    onTimeframeChange,
    skipLeaveGuard,
  }
}
