<template>
  <!-- ── 第 1 节：机器人信息（自 BotConfig 外提，P1-4C）── -->
      <div class="config-section">
        <div class="section-label">机器人信息</div>
        <div class="field-list">
          <div class="field-row">
            <div class="field-label">机器人名称</div>
            <div class="field-value">
              <el-input
                v-model="botBaseInfo.name"
                style="width: 100%"
              />
            </div>
          </div>

          <div class="field-row">
            <div class="field-label">交易所账户</div>
            <div class="field-value">
              <el-select
                v-model="botBaseInfo.exchangeAccountId"
                :placeholder="isSimulationValue ? '请选择模拟交易所账户' : '请选择真实交易所账户'"
                style="width: 100%"
                :clearable="isSimulationValue"
              >
                <el-option-group v-if="isSimulationValue && !exchangeAccounts.length">
                  <el-option
                    label="Demo"
                    :value="DRY_RUN_VALUE"
                  />
                </el-option-group>

                <el-option-group
                  v-if="exchangeAccounts.length"
                >
                  <el-option
                    v-for="acc in exchangeAccounts"
                    :key="acc.id"
                    :label="`${exchangeLabel(acc.exchange)} · ${acc.alias || '未命名'}${acc.isDefault ? ' (默认)' : ''}`"
                    :value="acc.id"
                  />
                </el-option-group>
              </el-select>

              <span class="inline-field__hint" style="margin-top: 4px">
                <template v-if="isDryRun">
                  Dry Run 使用实时行情模拟撮合，不产生真实订单
                </template>
                <template v-else>
                  实盘模式，将使用所选账户的 API 密钥下单
                </template>
              </span>
            </div>
          </div>

          <div class="field-row">
            <div class="field-label">交易对</div>
            <div class="field-value">
              <!-- 模式切换 -->
              <div style="margin-bottom: 8px;">
                <el-radio-group
                  v-model="pairSelectModeModel"
                  size="small"
                  :disabled="isPairSelectionModeLocked"
                >
                  <el-radio-button value="manual">手动选择</el-radio-button>
                  <el-radio-button value="scanner">多因子筛选</el-radio-button>
                  <el-radio-button v-if="strategyType === 'grid'" value="hedge">对冲模式</el-radio-button>
                </el-radio-group>
                <div v-if="isPairSelectionModeLocked" class="inline-field__hint text-warning" style="margin-top: 4px;">
                  机器人启动后不可更改选币模式，如需更换请新建机器人
                </div>
              </div>

              <!-- 手动模式 -->
              <el-select
                v-if="pairSelectMode === 'manual'"
                v-model="botBaseInfo.pair"
                multiple
                filterable
                :multiple-limit="isSinglePair ? 1 : 0"
                collapse-tags
                collapse-tags-tooltip
                :placeholder="isSinglePair ? '选择交易对（仅支持单个）' : '选择交易对（可多选）'"
                style="width: 100%"
                :loading="pairLoading"
              >
                <el-option
                  v-for="p in pairOptions"
                  :key="p.name"
                  :label="pairOptionLabel(p.name)"
                  :value="p.name"
                  :disabled="pairOptionTaken(p.name)"
                />
              </el-select>

              <!-- 多因子模式 -->
              <div v-if="pairSelectMode === 'scanner'" class="scanner-preview-box">
                <!-- ★ 去掉“尚未扫描”的文字提示，只保留标签列表 -->
                <div v-if="botBaseInfo.pair.length > 0" class="scanner-tags">
                  <el-tag
                    v-for="p in botBaseInfo.pair"
                    :key="p.name"
                    :type="p.direction === 'LONG' ? 'success' : 'danger'"
                    closable
                    @close="removePair(p.name)"
                  >
                    {{ p.name }} ({{ p.direction === 'LONG' ? '多' : '空' }})
                  </el-tag>
                </div>
                <div class="scanner-actions-row">
                  <el-select
                    v-if="showPinned"
                    v-model="pinnedPairsModel"
                    class="pinned-select"
                    multiple
                    filterable
                    collapse-tags
                    collapse-tags-tooltip
                    :multiple-limit="Math.max(1, Number(botBaseInfo.maxOpenTrades) || 1)"
                    :placeholder="`手选常驻交易对（${directionKey === 'short' ? '做空' : '做多'}·占用槽位，不参与评分/换币）`"
                  >
                    <el-option
                      v-for="p in pairOptions"
                      :key="p.name"
                      :label="pairOptionLabel(p.name)"
                      :value="p.name"
                    />
                  </el-select>
                  <el-button type="primary" plain @click="scannerVisible = true">
                    <el-icon><Aim /></el-icon> 打开多因子扫描
                  </el-button>
                </div>
                <div v-if="showPinned" class="inline-field__hint" style="margin-top: 4px;">
                  手选交易对恒占槽位、豁免评分/淘汰/入场趋势过滤，平仓后留在白名单；
                  「网格平仓后入场」开启时平仓后立即重开（绕过区间与首仓位置过滤）。
                </div>
                <div v-if="whitelistStatus && whitelistStatus.scanning" class="inline-field__hint" style="margin-top: 6px;">
                  动态白名单扫描中，完成后自动填入候选交易对…
                </div>
                <div
                  v-else-if="whitelistStatus && whitelistStatus.error"
                  class="inline-field__hint"
                  style="margin-top: 6px; color: var(--el-color-warning);"
                >
                  最近一次扫描未选出交易对：{{ whitelistStatus.error }}
                </div>
                <div
                  v-else-if="whitelistStatus && Array.isArray(whitelistStatus.whitelist) && whitelistStatus.whitelist.length === 0"
                  class="inline-field__hint"
                  style="margin-top: 6px; color: var(--el-color-warning);"
                >
                  当前有效白名单为空，策略会按重试间隔继续扫描补位（空白名单启动属正常状态）
                </div>
                <div v-if="pairStatusList.length > 0" class="pair-status-box">
                  <div class="inline-field__hint" style="margin-top: 6px;">
                    候选池 {{ pairStatusList.length }} 个 · 持仓 {{ holdingCount }} ·
                    槽位 {{ whitelistStatus.open_count }}/{{ whitelistStatus.max_open_trades
                    }}{{ whitelistStatus.full ? '（已满仓）' : '' }} · 准入分 {{ whitelistStatus.min_score }}
                  </div>
                  <div class="pair-status-list">
                    <span v-for="item in pairStatusList" :key="item.pair" class="pair-status-item">
                      <span class="pair-name">{{ shortPair(item.pair) }}</span>
                      <el-tag
                        v-if="item.pinned"
                        size="small"
                        type="warning"
                      >常驻</el-tag>
                      <el-tag
                        size="small"
                        :type="item.status === 'holding' ? 'success' : 'info'"
                      >{{ reasonLabel(item.reason) }}</el-tag>
                      <span v-if="item.score != null" class="pair-score">{{ Number(item.score).toFixed(1) }}</span>
                    </span>
                  </div>
                  <div class="inline-field__hint">
                    候选池 = 有资格开仓的备选；还需 新鲜信号 + 位置过滤 + 空余槽位 才会真正开仓。
                  </div>
                </div>
              </div>

              <!-- 对冲模式（仅网格）：单币多空对冲，保存时自动创建多/空两个机器人 -->
              <div v-if="isHedgeMode" class="scanner-preview-box">
                <div v-if="botBaseInfo.pair.length > 0" class="scanner-tags">
                  <el-tag
                    v-for="p in botBaseInfo.pair"
                    :key="p.name"
                    type="warning"
                    closable
                    @close="removePair(p.name)"
                  >
                    {{ p.name }} (对冲)
                  </el-tag>
                </div>
                <el-button type="primary" plain @click="hedgeScannerVisible = true">
                  <el-icon><Aim /></el-icon> 打开对冲扫描
                </el-button>
                <div class="inline-field__hint" style="margin-top: 6px;">
                  对冲模式将创建「名称-多」「名称-空」两个机器人，按同一组交易对做多/空对冲；
                  支持从对冲扫描结果多选（最多 = 最大对冲对数），每对含多/空两腿，资金按 N 对均摊
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
</template>

<script setup>
import { computed } from 'vue'
import { Aim } from '@element-plus/icons-vue'

const props = defineProps({
  config: { type: Object, required: true },
  accounts: { type: Array, default: () => [] },
  isSimulation: { type: Boolean, default: false },
  isDryRun: { type: Boolean, default: false },
  pairSelectMode: { type: String, required: true },
  isPairSelectionModeLocked: { type: Boolean, default: false },
  isSinglePair: { type: Boolean, default: false },
  pairLoading: { type: Boolean, default: false },
  pairOptions: { type: Array, default: () => [] },
  pairOptionLabel: { type: Function, required: true },
  pairOptionTaken: { type: Function, required: true },
  strategyType: { type: String, default: 'dca' },
  isHedgeMode: { type: Boolean, default: false },
  strategyConfig: { type: Object, default: () => ({}) },
  whitelistStatus: { type: Object, default: null },
  removePair: { type: Function, required: true },
  exchangeLabel: { type: Function, required: true },
})
const emit = defineEmits(['update:pairSelectMode', 'open-scanner', 'open-hedge-scanner'])

// ★ 必须用 computed 跟随 props：父组件 loadBotDetail / 模式切换 watch 会
// 整体替换 botBaseInfo.value = {...}（新对象）并替换 .pair 数组，setup 期
// 一次性捕获 const botBaseInfo = props.config 拿到的是旧对象，后续字段写入
// 落到已脱离父 ref 的旧对象上（手动选币/价格区间 pair 为空即由此而来）。
// computed 每次求值取当前 props.config；字段级写入 (botBaseInfo.pair = [...]）
// 写的是返回对象字段，不触发 computed setter，父子仍是同一响应对象。
const botBaseInfo = computed(() => props.config)
const exchangeAccounts = computed(() => props.accounts)
const DRY_RUN_VALUE = '__dry_run__'
const modeStore = { isSimulation: computed(() => props.isSimulation) }
const isSimulationValue = computed(() => props.isSimulation)
const scannerVisible = computed({
  get: () => false,
  set: () => emit('open-scanner'),
})
const hedgeScannerVisible = computed({
  get: () => false,
  set: () => emit('open-hedge-scanner'),
})
const pairSelectModeModel = computed({
  get: () => props.pairSelectMode,
  set: (v) => emit('update:pairSelectMode', v),
})

const directionKey = computed(() =>
  String(botBaseInfo.value?.direction || 'long').toLowerCase()
)
const pinnedFieldKey = computed(() =>
  directionKey.value === 'short' ? 'pinned_pairs_short' : 'pinned_pairs'
)
const showPinned = computed(() => {
  if (props.strategyType !== 'grid' || props.isHedgeMode) return false
  return directionKey.value !== ''
})
const pinnedPairsModel = computed({
  get: () => {
    const pairs = props.strategyConfig?.grid?.[pinnedFieldKey.value]
    return Array.isArray(pairs) ? pairs : []
  },
  set: (v) => {
    const grid = props.strategyConfig?.grid
    if (!grid) return
    grid[pinnedFieldKey.value] = Array.isArray(v) ? v.filter(Boolean) : []
  },
})

const pairStatusList = computed(() => {
  const list = props.whitelistStatus?.pair_status
  return Array.isArray(list) ? list : []
})
const holdingCount = computed(() =>
  pairStatusList.value.filter((item) => item.status === 'holding').length
)
const shortPair = (pair) => String(pair || '').split('/')[0]
const REASON_LABELS = {
  holding: '持仓中',
  slot_full: '槽位已满',
  no_score: '无评分/硬过滤',
  score_low: '评分不足',
  waiting_signal: '候选·等信号',
  scan_lock: '扫描锁/换币挂起',
  whitelist: '不在白名单',
  duplicate_candle: '同K已尝试',
  stale_data: '行情过期',
  same_side_open: '已有同向持仓',
  range: '价格区间外',
  entry_position: '入场位置过滤',
  min_notional: '低于最小下单额',
  margin_limit: '保证金占用限制',
  trend: '趋势过滤',
  ema_filter: 'EMA 排列过滤',
  daily_filter: '日线过滤',
  elastic: '弹性槽位拦截',
  swap_gain_low: '换币增益不足',
  score_low_stale: '旧快照评分不足',
  score_stale: '评分过期',
  signal_expired: '信号过期',
  price_drift: '价格漂移过大',
  disabled: '未启用',
}
const reasonLabel = (reason) => REASON_LABELS[String(reason || '')] || String(reason || '-')
</script>

<style scoped>
.base-single {
  display: block;
}

.config-section {
  padding: 14px 20px;
  border-bottom: 1px solid var(--el-border-color-lighter);
}
.config-section:last-child {
  border-bottom: none;
}

.config-section {
  padding: 14px 20px;
  border-bottom: 1px solid var(--el-border-color-lighter);
}
.config-section:last-child {
  border-bottom: none;
}

.section-label {
  font-size: 14px;
  font-weight: 600;
  color: var(--el-color-primary);
  margin-bottom: 10px;
  padding-left: 8px;
  border-left: 3px solid var(--el-color-primary);
  display: inline-flex;
  align-items: center;
}

/* 提示图标：金额模式 / 机器人风控 复用 */
.section-label__info {
  margin-left: 4px;
  color: var(--el-color-info);
  cursor: help;
  font-size: 13px;
  vertical-align: middle;
  transition: color 0.2s;
}

.section-label__info:hover {
  color: var(--el-color-primary);
}

/* ══════════════════════════════════════════════════════════════════
 * 字段列表
 * ══════════════════════════════════════════════════════════════════ */
.section-label__info {
  margin-left: 4px;
  color: var(--el-color-info);
  cursor: help;
  font-size: 13px;
  vertical-align: middle;
  transition: color 0.2s;
}

.section-label__info:hover {
  color: var(--el-color-primary);
}

/* ══════════════════════════════════════════════════════════════════
 * 字段列表
 * ══════════════════════════════════════════════════════════════════ */
.field-list {
  display: flex;
  flex-direction: column;
  gap: 0;
}

.field-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 8px 0;
  border-bottom: 1px dashed var(--el-border-color-lighter);
  min-height: 38px;
}
.field-row:last-child {
  border-bottom: none;
}

.field-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 8px 0;
  border-bottom: 1px dashed var(--el-border-color-lighter);
  min-height: 38px;
}
.field-row:last-child {
  border-bottom: none;
}

.field-row--switch {
  align-items: center;
  padding: 10px 0;
}

.field-row--sub {
  background: var(--el-fill-color-extra-light);
  padding: 10px 12px;
  border-radius: 6px;
  margin-bottom: 6px;
}

.field-label {
  flex: 0 0 120px;
  font-size: 14px;
  color: var(--el-text-color-regular);
  line-height: 1.4;
}

.field-label > span {
  font-weight: 600;
  color: var(--el-text-color-primary);
  font-size: 14px;
  display: inline-flex;
  align-items: center;
}

.field-label {
  flex: 0 0 120px;
  font-size: 14px;
  color: var(--el-text-color-regular);
  line-height: 1.4;
}

.field-label > span {
  font-weight: 600;
  color: var(--el-text-color-primary);
  font-size: 14px;
  display: inline-flex;
  align-items: center;
}

.field-hint {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--el-text-color-secondary);
  font-weight: normal;
  line-height: 1.4;
}

.field-value {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.field-value--right {
  flex-direction: row;
  justify-content: flex-end;
  align-items: center;
}

/* ══════════════════════════════════════════════════════════════════
 * 内联分组
 * ══════════════════════════════════════════════════════════════════ */
.inline-group {
  display: flex;
  align-items: center;
  gap: 20px;
  flex-wrap: wrap;
}

.inline-group--inputs {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  width: 100%;
  align-items: start;
}

.inline-group--triple {
  display: flex;
  align-items: flex-start;
  gap: 24px;
  flex-wrap: wrap;
  width: 100%;
}

.inline-group--risk {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
  width: 100%;
}

.inline-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.inline-field--compact {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.inline-field__label {
  font-size: 13px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
}

.inline-field__hint {
  font-size: 12px;
  color: var(--el-text-color-placeholder);
  line-height: 1.3;
  margin-top: 2px;
  display: block;
}

.inline-check {
  margin-left: 4px;
}

.scanner-actions-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
}
.pinned-select {
  flex: 1;
  min-width: 0;
}
.scanner-actions-row .el-button {
  flex: 0 0 auto;
}
.pair-status-box {
  margin-top: 6px;
}
.pair-status-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 12px;
  margin-top: 6px;
}
.pair-status-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
}
.pair-name {
  font-weight: 600;
}
.pair-score {
  color: var(--el-text-color-secondary);
}
</style>
