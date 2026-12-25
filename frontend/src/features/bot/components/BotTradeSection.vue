<template>
  <!-- ── 第 2 节：交易参数 ── -->
      <div class="config-section">
        <div class="section-label">交易参数</div>
        <div class="field-list">
          <!-- 交易模式 / 持仓模式 / 方向 -->
          <div class="field-row">
            <div class="field-label">交易模式</div>
            <div class="field-value">
              <div class="inline-group inline-group--triple">
                <div class="inline-field">
                  <span class="inline-field__label">模式</span>
                  <el-radio-group v-model="botBaseInfo.tradingMode" :disabled="isLocked">
                    <el-radio-button value="futures">合约</el-radio-button>
                    <el-radio-button value="spot" :disabled="isHedgeMode">现货</el-radio-button>
                  </el-radio-group>
                </div>

                <div
                  v-if="botBaseInfo.tradingMode === 'futures'"
                  class="inline-field"
                >
                  <span class="inline-field__label">持仓</span>
                  <el-radio-group v-model="botBaseInfo.marginMode" :disabled="isLocked">
                    <el-radio-button value="cross">全仓</el-radio-button>
                    <el-radio-button value="isolated">逐仓</el-radio-button>
                  </el-radio-group>
                </div>

                <div class="inline-field">
                  <span class="inline-field__label">方向</span>
                  <el-radio-group v-model="botBaseInfo.direction" :disabled="isLocked || isHedgeMode">
                    <el-radio-button value="long">做多</el-radio-button>
                    <el-radio-button
                      value="short"
                      :disabled="botBaseInfo.tradingMode === 'spot' || isLocked || isHedgeMode"
                    >
                      做空
                    </el-radio-button>
                    <el-radio-button
                      v-if="strategyType !== 'grid' || isHedgeMode"
                      value="both"
                      :disabled="botBaseInfo.tradingMode === 'spot' || isLocked || isHedgeMode"
                    >
                      双向
                    </el-radio-button>
                  </el-radio-group>
                  <!-- ★ 新增：被锁定时的提示 -->
                  <span v-if="isHedgeMode" class="inline-field__hint text-warning" style="margin-top: 4px;">
                    对冲模式固定多空双向（将创建两个机器人）
                  </span>
                  <span v-else-if="isLocked" class="inline-field__hint text-warning">
                    持仓中，不可修改模式/方向
                  </span>
                </div>
              </div>
            </div>
          </div>

          <!-- 机器人可用资金 / 单笔保证金 -->
          <div class="field-row">
            <div class="field-label">资金</div>
            <div class="field-value">
              <div class="inline-group inline-group--inputs">
                <div class="inline-field" style="position: relative;">
                  <span class="inline-field__label">机器人可用资金 (USDT)</span>
                      <el-input-number
                        v-model="botBaseInfo.capital"
                        :min="capitalMin" :max="capitalMax"
                        :step="10"
                        :placeholder="liveBalanceLoading ? '正在获取余额...' : '请输入资金'"
                        :disabled="false"
                        controls-position="right"
                        style="width: 100%"
                      />
                  <!-- ★ 新增：最低启动资金提示 -->
                  <span
                    v-if="strategyType === 'grid' && minGridCapital > 0"
                    class="inline-field__hint"
                    :style="{ color: botBaseInfo.capital < minGridCapital ? 'var(--el-color-danger)' : 'var(--el-text-color-placeholder)' }"
                    style="margin-top: 4px;"
                  >
                    <template v-if="isHedgeMode">
                      当前配置建议最低总资金：<b>{{ minGridCapital.toFixed(2) }} USDT</b>
                      <span class="text-secondary">(多/空两个机器人各分一半，共 {{ botBaseInfo.maxOpenTrades }} 对，单对单边约 {{ (minGridCapital / 2 / Math.max(1, botBaseInfo.maxOpenTrades)).toFixed(2) }} U)</span>
                    </template>
                    <template v-else-if="pairSelectMode === 'scanner'">
                      当前配置建议最低总资金：<b>{{ minGridCapital.toFixed(2) }} USDT</b>
                      <span class="text-secondary">(并发 {{ botBaseInfo.maxOpenTrades }} 个币，单币约 {{ (minGridCapital / botBaseInfo.maxOpenTrades).toFixed(2) }} U)</span>
                    </template>
                    <template v-else>
                      当前配置建议最低资金：<b>{{ minGridCapital.toFixed(2) }} USDT</b>
                    </template>

                    <span v-if="botBaseInfo.capital < minGridCapital">
                      （资金过低，极易产生无法平仓的尾仓！）
                    </span>
                  </span>
                </div>

                <!-- ★ 网格模式：单笔保证金显示为只读「每格金额」 -->
                <div class="inline-field" style="position: relative;">
                  <template v-if="strategyType === 'grid'">
                    <span class="inline-field__label">每格金额 (USDT)</span>
                    <el-input :model-value="gridPerGridText" readonly style="width: 100%" />
                    <span class="inline-field__hint" v-if="isScannerLikeMode">
                      <template v-if="isHedgeMode">(当前按多/空两个机器人 × {{ botBaseInfo.maxOpenTrades }} 个交易对均摊)</template>
                      <template v-else>(当前按 {{ botBaseInfo.maxOpenTrades }} 个交易对均摊)</template>
                    </span>
                  </template>
                  <template v-else>
                    <span class="inline-field__label">单笔保证金 (USDT)</span>
                    <el-input-number
                      v-model="botBaseInfo.stakeAmount"
                      :min="1" :step="10"
                      controls-position="right"
                      style="width: 100%"
                    />
                  </template>
                </div>
              </div>
            </div>
          </div>

          <!-- 持仓杠杆 / 最大持仓数 -->
          <div class="field-row">
            <div class="field-label">持仓</div>
            <div class="field-value">
              <div class="inline-group inline-group--inputs">

                <!-- ★ 修改点 1：去掉 position: relative 和 padding-bottom，让内容自动撑开 -->
                <div class="inline-field">
                  <span class="inline-field__label">杠杆</span>
                  <el-input-number
                    v-model="botBaseInfo.leverage"
                    :min="1"
                    :max="botBaseInfo.tradingMode === 'spot' ? 1 : 100"
                    :disabled="botBaseInfo.tradingMode === 'spot' || isLocked"
                    :step="1"
                    controls-position="right"
                    style="width: 100%"
                  />
                  <!-- ★ 修改点 2：去掉 absolute-hint 类，使用 inline-field__hint 统一风格 -->
                  <span v-if="isLocked" class="inline-field__hint text-warning" style="margin-top: 4px;">
                    持仓中，不可修改杠杆
                  </span>
                </div>

                <!-- ★ 同样去掉 position: relative 和 padding-bottom -->
                <div class="inline-field">
                  <span class="inline-field__label">{{ pairSelectMode === 'hedge' ? '最大对冲对数' : '最大持仓数' }}</span>
                  <el-input-number
                      v-model="botBaseInfo.maxOpenTrades"
                      :min="1"
                      :max="(pairSelectMode === 'scanner' || pairSelectMode === 'hedge') ? undefined : 1"
                      :step="1"
                      :disabled="strategyType === 'grid' && pairSelectMode !== 'scanner' && pairSelectMode !== 'hedge'"
                      controls-position="right"
                      style="width: 100%"
                    />
                  <span v-if="pairSelectMode === 'hedge'" class="inline-field__hint" style="margin-top: 4px;">
                    同时持有的交易对数（每对含多/空两腿，资金按 N 对均摊）
                  </span>
                </div>
              </div>
            </div>
          </div>

          <!-- ★ 新增：订单类型展示 -->
          <div class="field-row" style="border-top: 1px dashed var(--el-border-color-lighter); padding-top: 12px;">
            <div class="field-label">订单类型</div>
            <div class="field-value">
              <el-radio-group :model-value="strategyType === 'grid' ? 'market' : 'limit'" disabled>
                <el-radio-button value="limit">限价单 (Limit)</el-radio-button>
                <el-radio-button value="market">市价单 (Market)</el-radio-button>
              </el-radio-group>
              <span class="inline-field__hint">
                {{ strategyType === 'grid'
                  ? '网格策略暂时只支持市价单'
                  : '当前策略使用限价单，降低滑点' }}
              </span>
            </div>
          </div>
          
          <!-- 金额模式 (网格不显示) -->
          <div class="field-row" v-if="strategyType !== 'grid'">
            <div class="field-label">
              <span>
                金额模式
                <el-tooltip placement="top" effect="dark">
                  <template #content>
                    影响 DCA、网格、趋势加仓、TP 减仓、浮盈回补 的金额单位
                  </template>
                  <el-icon class="section-label__info"><InfoFilled /></el-icon>
                </el-tooltip>
              </span>
            </div>
            <div class="field-value">
              <el-radio-group
                :model-value="currentStrategy.amount_mode"
                @update:model-value="val => currentStrategy.amount_mode = val"
              >
                <el-radio-button value="amount">固定金额</el-radio-button>
                <el-radio-button value="percent">百分比</el-radio-button>
              </el-radio-group>
            </div>
          </div>
        </div>
      </div>

  <!-- ── 第 3 节：机器人风控 ── -->
      <div class="config-section">
        <div class="section-label">机器人风控</div>
        <div class="field-list">

          <!-- 止盈 -->
          <div class="field-row field-row--switch">
            <div class="field-label">
              <span>
                启用止盈
                <el-tooltip placement="top" effect="dark">
                  <template #content>
                    账户总盈亏达到阈值时平掉全部仓位并停止机器人
                  </template>
                  <el-icon class="section-label__info"><InfoFilled /></el-icon>
                </el-tooltip>
              </span>
            </div>
            <div class="field-value field-value--right">
              <el-switch v-model="botRisk.tp_enabled" />
            </div>
          </div>

          <div v-if="botRisk.tp_enabled" class="field-row field-row--sub">
            <div class="field-label">止盈设置</div>
            <div class="field-value">
              <div class="inline-group inline-group--risk">
                <el-radio-group v-model="botRisk.tp_mode" size="small">
                  <el-radio-button value="amount">金额</el-radio-button>
                  <el-radio-button value="ratio">百分比</el-radio-button>
                </el-radio-group>

                <div class="inline-field inline-field--compact">
                  <span class="inline-field__label">
                    {{ botRisk.tp_mode === 'amount' ? '阈值 (USDT)' : '阈值 (%)' }}
                  </span>
                  <el-input-number
                    v-if="botRisk.tp_mode === 'amount'"
                    v-model="botRisk.tp_amount"
                    :min="0" :step="1"
                    controls-position="right"
                    style="width: 140px"
                  />
                  <el-input-number
                    v-else
                    v-model="botRisk.tp_ratio"
                    :min="0" :step="0.1" :precision="2"
                    controls-position="right"
                    style="width: 140px"
                  />
                </div>

                <el-checkbox
                  v-model="botRisk.auto_stop_on_tp"
                  class="inline-check"
                >
                  触发后停止机器人
                </el-checkbox>
              </div>
            </div>
          </div>

          <!-- 止损 -->
          <div class="field-row field-row--switch">
            <div class="field-label">
              <span>
                启用止损
                <el-tooltip placement="top" effect="dark">
                  <template #content>
                    账户总亏损达到阈值时平掉全部仓位并停止机器人
                  </template>
                  <el-icon class="section-label__info"><InfoFilled /></el-icon>
                </el-tooltip>
              </span>
            </div>
            <div class="field-value field-value--right">
              <el-switch v-model="botRisk.sl_enabled" />
            </div>
          </div>

          <div v-if="botRisk.sl_enabled" class="field-row field-row--sub">
            <div class="field-label">止损设置</div>
            <div class="field-value">
              <div class="inline-group inline-group--risk">
                <el-radio-group v-model="botRisk.sl_mode" size="small">
                  <el-radio-button value="amount">金额</el-radio-button>
                  <el-radio-button value="ratio">百分比</el-radio-button>
                </el-radio-group>

                <div class="inline-field inline-field--compact">
                  <span class="inline-field__label">
                    {{ botRisk.sl_mode === 'amount' ? '阈值 (USDT)' : '阈值 (%)' }}
                  </span>
                  <el-input-number
                    v-if="botRisk.sl_mode === 'amount'"
                    v-model="botRisk.sl_amount"
                    :min="0" :step="1"
                    controls-position="right"
                    style="width: 140px"
                  />
                  <el-input-number
                    v-else
                    v-model="botRisk.sl_ratio"
                    :min="0" :step="0.1" :precision="2"
                    controls-position="right"
                    style="width: 140px"
                  />
                </div>

                <el-checkbox
                  v-model="botRisk.auto_stop_on_sl"
                  class="inline-check"
                >
                  触发后停止机器人
                </el-checkbox>
              </div>
            </div>
          </div>

          <!-- 追踪止损 -->
          <div class="field-row field-row--switch">
            <div class="field-label">
              <span>
                启用追踪止损
                <el-tooltip placement="top" effect="dark">
                  <template #content>
                    浮盈达到激活线后，从最高点回撤超过阈值即平仓并停止机器人
                  </template>
                  <el-icon class="section-label__info"><InfoFilled /></el-icon>
                </el-tooltip>
              </span>
            </div>
            <div class="field-value field-value--right">
              <el-switch v-model="botRisk.trail_enabled" />
            </div>
          </div>

          <div v-if="botRisk.trail_enabled" class="field-row field-row--sub">
            <div class="field-label">追踪设置</div>
            <div class="field-value">
              <div class="inline-group inline-group--risk">
                <el-radio-group v-model="botRisk.trail_mode" size="small">
                  <el-radio-button value="amount">金额</el-radio-button>
                  <el-radio-button value="ratio">百分比</el-radio-button>
                </el-radio-group>

                <div class="inline-field inline-field--compact">
                  <span class="inline-field__label">
                    {{ botRisk.trail_mode === 'amount' ? '触发盈亏 (USDT)' : '触发盈亏 (%)' }}
                  </span>
                  <el-input-number
                    v-if="botRisk.trail_mode === 'amount'"
                    v-model="botRisk.trail_activate_amount"
                    :step="1"
                    controls-position="right"
                    style="width: 140px"
                  />
                  <el-input-number
                    v-else
                    v-model="botRisk.trail_activate_ratio"
                    :step="0.1" :precision="2"
                    controls-position="right"
                    style="width: 140px"
                  />
                </div>

                <div class="inline-field inline-field--compact">
                  <span class="inline-field__label">
                    {{ botRisk.trail_mode === 'amount' ? '追踪止损 (USDT)' : '追踪止损 (%)' }}
                  </span>
                  <el-input-number
                    v-if="botRisk.trail_mode === 'amount'"
                    v-model="botRisk.trail_drawdown_amount"
                    :min="0" :step="1"
                    controls-position="right"
                    style="width: 140px"
                  />
                  <el-input-number
                    v-else
                    v-model="botRisk.trail_drawdown_ratio"
                    :min="0" :step="0.1" :precision="2"
                    controls-position="right"
                    style="width: 140px"
                  />
                </div>

                <el-checkbox
                  v-model="botRisk.auto_stop_on_trail"
                  class="inline-check"
                >
                  触发后停止机器人
                </el-checkbox>
              </div>

              <div class="field-hint" style="margin-top: 6px">
                先达到「触发盈亏」激活追踪，随后从浮盈最高点回撤「追踪止损」值时平仓
              </div>
            </div>
          </div>

        </div>
      </div>
</template>

<script setup>
import { computed } from 'vue'
import { InfoFilled } from '@element-plus/icons-vue'

const props = defineProps({
  config: { type: Object, required: true },
  risk: { type: Object, required: true },
  strategyType: { type: String, default: 'dca' },
  isHedgeMode: { type: Boolean, default: false },
  isLocked: { type: Boolean, default: false },
  isScannerLikeMode: { type: Boolean, default: false },
  pairSelectMode: { type: String, required: true },
  capitalMin: { type: Number, default: 0 },
  capitalMax: { type: Number, default: undefined },
  liveBalanceLoading: { type: Boolean, default: false },
  minGridCapital: { type: Number, default: 0 },
  gridPerGridText: { type: String, default: '' },
  currentStrategy: { type: Object, required: true },
})

// ★ 必须用 computed 跟随 props：父组件整体替换 botBaseInfo.value / botRisk.value
// （loadBotDetail）后，setup 期捕获的对象会过期、写入丢失（字段级写入不触发
// computed setter，返回的始终是当前 props 对象）。
const botBaseInfo = computed(() => props.config)
const botRisk = computed(() => props.risk)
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
</style>
