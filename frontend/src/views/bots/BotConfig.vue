<template>
  <div class="bot-config-page">
    <!-- 顶部返回栏 -->
    <div class="config-header">
      <el-button :icon="ArrowLeft" text @click="goBack">返回列表</el-button>
      <h2 class="config-title">{{ pageTitle }}</h2>
    </div>

    <div class="config-layout">
      <!-- ============ 左列 ============ -->
      <div class="config-left">
        <el-card class="unified-card" shadow="never">
          <template #header>
            <div class="card-head">
              <span class="card-head__title">基础配置</span>
              <el-text type="info" size="small">
                机器人信息 · 交易参数 · 机器人风控
              </el-text>
            </div>
          </template>

          <div class="base-single">
            <!-- ── 第 1 节：机器人信息 ── -->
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
                      :placeholder="modeStore.isSimulation.value ? '请选择模拟交易所账户' : '请选择真实交易所账户'"
                      style="width: 100%"
                      :clearable="modeStore.isSimulation.value"
                    >
                      <el-option-group v-if="modeStore.isSimulation.value && !exchangeAccounts.length">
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
                        v-model="pairSelectMode"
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
                      <el-button type="primary" plain @click="scannerVisible = true">
                        <el-icon><Aim /></el-icon> 打开多因子扫描
                      </el-button>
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
                        对冲模式将创建「名称-多」「名称-空」两个机器人对冲同一交易对，资金对半分；
                        仅支持从对冲扫描结果中选择 1 个交易对
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>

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
                            <span class="text-secondary">(多/空两个机器人各分一半，单边约 {{ (minGridCapital / 2).toFixed(2) }} U)</span>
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
                            <template v-if="isHedgeMode">(当前按多/空两个机器人均摊)</template>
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
                        <span class="inline-field__label">最大持仓数</span>
                        <el-input-number
                            v-model="botBaseInfo.maxOpenTrades"
                            :min="1"
                            :max="pairSelectMode === 'scanner' ? undefined : 1"
                            :step="1"
                            :disabled="strategyType === 'grid' && pairSelectMode !== 'scanner'"
                            controls-position="right"
                            style="width: 100%"
                          />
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
          </div>
        </el-card>

        <!-- ★ 策略配置区 -->
        <el-card class="strategy-card" shadow="never">
          <template #header>
            <div class="card-head">
              <span class="card-head__title">
                {{ strategyDef.label }} 配置
              </span>
              <el-text type="info" size="small">
                {{ botBaseInfo.direction === 'short' ? '空头策略' : '多头策略' }}
              </el-text>
            </div>
          </template>

          <component
            :is="strategyDef.panel"
            :config="strategyConfig"
            :capital="isHedgeMode ? (botBaseInfo.capital / 2) : (isScannerMode ? (botBaseInfo.capital / Math.max(1, botBaseInfo.maxOpenTrades)) : botBaseInfo.capital)"
            :pair="botBaseInfo.pair?.[0]?.name || botBaseInfo.pair?.[0] || ''"
            :direction="isHedgeMode ? (strategyConfig.grid?.hedge_side === 'short' ? 'short' : 'long') : botBaseInfo.direction"
            :bot-id="botId"
            :leverage="botBaseInfo.leverage"
            :is-scanner="isScannerLikeMode"
            :hedge-mode="isHedgeMode"
            :max-open-trades="isHedgeMode ? 1 : (botBaseInfo.maxOpenTrades || 1)"
            @save="handleSaveStrategy"
            @timeframe-change="onTimeframeChange"
            @min-capital-change="onMinCapitalChange"
          />
        </el-card>
      </div>

      <!-- ============ 右列：回测区域 ============ -->
      <div class="config-right">
        <el-card class="backtest-card" shadow="never" :class="{ 'is-running': isAnyRunning }">
          <template #header>
            <div class="bt-header">
              <span class="bt-header__title">回测</span>
              <div class="bt-date-picker">
                <el-radio-group
                  v-model="rangePreset"
                  size="small"
                  @change="onPresetChange"
                >
                  <el-radio-button value="7">7天</el-radio-button>
                  <el-radio-button value="30">30天</el-radio-button>
                  <el-radio-button value="60">60天</el-radio-button>
                  <el-radio-button value="90">90天</el-radio-button>
                  <el-radio-button value="180">半年</el-radio-button>
                  <el-radio-button value="365">一年</el-radio-button>
                  <el-radio-button value="custom">自定义</el-radio-button>
                </el-radio-group>

                <div v-if="rangePreset === 'custom'" class="bt-date-row">
                  <el-date-picker
                    v-model="customStart"
                    type="date"
                    placeholder="开始日期"
                    value-format="YYYYMMDD"
                    format="YYYY-MM-DD"
                    :disabled-date="disabledStartDate"
                    :disabled="backtesting"
                    size="small"
                    class="bt-date-single"
                    @change="onCustomDateChange"
                  />

                  <span class="bt-range-sep">至</span>

                  <el-date-picker
                    v-model="customEnd"
                    type="date"
                    placeholder="结束日期"
                    value-format="YYYYMMDD"
                    format="YYYY-MM-DD"
                    :disabled-date="disabledEndDate"
                    :disabled="backtesting"
                    size="small"
                    class="bt-date-single"
                    @change="onCustomDateChange"
                  />
                </div>

                <div class="bt-range-display">
                  <span class="bt-range-display__label">当前区间（滚动窗口）：</span>
                  <span class="bt-range-display__value">{{ displayRange }}</span>
                </div>
              </div>
            </div>
          </template>

          <el-alert
            v-if="downloadExcludedPairs.length && !isAnyRunning"
            class="bt-preflight-alert"
            type="warning"
            :closable="true"
            :title="`下载预检已过滤 ${downloadExcludedPairs.length} 个不支持的交易对`"
            :description="downloadExcludedSummary"
            @close="downloadExcludedPairs = []"
          />

          <el-alert
            v-if="backtestExcludedPairs.length && !isAnyRunning"
            class="bt-preflight-alert"
            type="warning"
            :closable="true"
            :title="`预检已过滤 ${backtestExcludedPairs.length} 个交易对`"
            :description="backtestExcludedSummary"
            @close="backtestExcludedPairs = []"
          />

          <el-alert
            v-if="backtestError && !isAnyRunning"
            class="bt-failure-alert"
            type="error"
            :closable="true"
            title="回测失败"
            @close="backtestError = ''"
          >
            <div v-if="backtestErrorStage" class="bt-failure__stage">
              阶段：{{ backtestErrorStage }}
            </div>
            <pre class="bt-failure__text">{{ backtestError }}</pre>
            <el-button
              v-if="backtestJobId"
              size="small"
              text
              :icon="View"
              @click="toggleBacktestLogs"
            >
              {{ backtestLogsVisible ? '隐藏回测日志' : '查看回测日志' }}
            </el-button>
          </el-alert>

          <div v-if="backtestJobId && !backtesting" class="bt-progress__actions" style="margin-bottom:8px;">
            <span style="font-size:12px;color:var(--el-text-color-secondary);">上次回测已保存在服务端日志（30 分钟内）</span>
            <el-button size="small" text :icon="View" @click="toggleBacktestLogs">
              {{ backtestLogsVisible ? '隐藏上次回测日志' : '查看上次回测日志' }}
            </el-button>
          </div>

          <pre
            v-if="!backtesting && backtestLogsVisible"
            ref="backtestLogPanel"
            class="bt-log-view"
            @scroll="handleBacktestLogScroll"
          >{{ backtestLogText }}</pre>

          <div v-if="downloading" class="bt-progress">
            <el-progress
              :percentage="Math.min(100, Math.round(downloadPercent))"
              :stroke-width="10"
              :status="downloadPercent >= 100 ? 'success' : undefined"
              striped
              striped-flow
            >
              <span class="bt-progress__pct">
                {{ Math.round(downloadPercent) }}%
              </span>
            </el-progress>

            <div class="bt-progress__row">
              <span class="bt-progress__stage">
                <el-icon class="is-loading"><Loading /></el-icon>
                {{ downloadStage || '下载中…' }}
              </span>
              <span class="bt-progress__elapsed">
                ⏱ {{ formatElapsed(downloadElapsed) }}
              </span>
              <span v-if="downloadProgressTotal" class="bt-progress__count">
                {{ downloadProgressCurrent }}/{{ downloadProgressTotal }} 文件
              </span>
            </div>

            <div class="bt-progress__tip">
              多因子模式先准备全市场筛选数据，再下载历史入选交易对的回测周期；进度按数据文件统计
            </div>

            <div class="bt-progress__actions">
              <el-button
                size="small"
                text
                :icon="View"
                @click="toggleDownloadLogs"
              >
                {{ downloadLogsVisible ? '隐藏日志' : '查看实时日志' }}
              </el-button>
              <el-button size="small" @click="handleCancelDownload">
                取消下载
              </el-button>
            </div>
            <pre
              v-if="downloadLogsVisible"
              ref="downloadLogPanel"
              class="bt-log-view"
              @scroll="handleDownloadLogScroll"
            >{{ downloadLogText }}</pre>
          </div>

          <div v-else-if="backtesting" class="bt-progress">
            <el-progress
              :percentage="Math.min(100, Math.round(backtestPercent))"
              :stroke-width="10"
              :status="backtestPercent >= 100 ? 'success' : undefined"
              striped
              striped-flow
            >
              <span class="bt-progress__pct">
                {{ Math.round(backtestPercent) }}%
              </span>
            </el-progress>

            <div class="bt-progress__row">
              <span class="bt-progress__stage">
                <el-icon class="is-loading"><Loading /></el-icon>
                {{ backtestStage || '准备中…' }}
              </span>
              <span class="bt-progress__elapsed">
                ⏱ {{ formatElapsed(backtestElapsed) }}
              </span>
            </div>

            <div class="bt-progress__tip">
              回测运行中，可继续调整左侧参数；本次结果使用点「回测」瞬间的参数快照
            </div>

            <div class="bt-progress__actions">
              <el-button
                size="small"
                text
                :icon="View"
                @click="toggleBacktestLogs"
              >
                {{ backtestLogsVisible ? '隐藏日志' : '查看实时日志' }}
              </el-button>
              <el-button size="small" @click="handleCancelBacktest">
                取消回测
              </el-button>
            </div>
            <pre
              v-if="backtestLogsVisible"
              ref="backtestLogPanel"
              class="bt-log-view"
              @scroll="handleBacktestLogScroll"
            >{{ backtestLogText }}</pre>
          </div>

          <el-empty
            v-else-if="!backtestResult && !backtestError"
            :image-size="72"
            description="选择时间区间后，点击下方「回测」按钮查看结果"
          />

          <div v-else-if="backtestResult" class="backtest-result">
            <div class="bt-result-actions">
              <div class="bt-result-actions__info">
                <span class="bt-result-actions__title">回测结果</span>
                <span
                  v-if="backtestResult.summary?.backtest_start"
                  class="bt-result-actions__range"
                >
                  <el-icon><Calendar /></el-icon>
                  {{ backtestResult.summary.backtest_start }} ~ {{ backtestResult.summary.backtest_end }}
                </span>
              </div>
              <div class="bt-result-actions">
                <el-button
                  class="bt-report-button"
                  type="primary"
                  size="small"
                  :icon="Download"
                  :loading="downloadingReport"
                  title="下载包含汇总指标与逐笔订单明细的 TXT 报告"
                  @click="handleDownloadBacktestReport"
                >
                  {{ downloadingReport ? '生成中…' : '下载回测报告' }}
                </el-button>
                <el-button
                  class="bt-report-button"
                  type="info"
                  size="small"
                  :icon="Download"
                  :loading="downloadingLogs"
                  title="下载回测运行日志"
                  @click="handleDownloadBacktestLogs"
                >
                  {{ downloadingLogs ? '生成中…' : '下载回测日志' }}
                </el-button>
                <el-button
                  class="bt-report-button"
                  type="info"
                  size="small"
                  text
                  :icon="View"
                  @click="toggleBacktestLogs"
                >
                  {{ backtestLogsVisible ? '隐藏回测日志' : '查看回测日志' }}
                </el-button>
              </div>
            </div>

            <!-- 对冲双腿回测：模式说明 + 两腿摘要 -->
            <div v-if="backtestResult.hedge" class="bt-section bt-hedge">
              <div class="bt-section__title">对冲双腿回测</div>
              <el-alert
                type="info"
                :closable="false"
                show-icon
                class="bt-hedge__alert"
              >
                <template #title>
                  {{ backtestResult.hedge.switch_enabled
                    ? '共享钱包双腿 + 联合止盈换币（仿真）'
                    : (backtestResult.hedge.combo_close_enabled
                      ? '共享钱包双腿 + 联合止盈平仓（不换币）'
                      : '共享钱包双腿固定单币') }}
                </template>
                <div class="bt-hedge__desc">
                  {{ backtestResult.hedge.switch_enabled
                    ? '单策略同时回测多空两腿，共享同一钱包/时钟/风险敞口；组合利润触达目标时强平全部持仓，双腿空仓后按历史扫描排名换币。'
                    : (backtestResult.hedge.combo_close_enabled
                      ? '单策略同时回测多空两腿，共享同一钱包/时钟/风险敞口；组合利润触达目标时强平全部持仓，按配置不换币。'
                      : '单策略同时回测多空两腿，共享同一钱包/时钟/风险敞口；未启用联合止盈，不模拟平仓换币。') }}
                </div>
                <div v-if="backtestResult.hedge.group_name || backtestResult.hedge.pair || backtestResult.hedge.temporary" class="bt-hedge__meta">
                  <span v-if="backtestResult.hedge.temporary">草稿临时配置（未创建机器人）</span>
                  <span v-if="backtestResult.hedge.group_name">对冲组：{{ backtestResult.hedge.group_name }}</span>
                  <span v-if="backtestResult.hedge.pair">固定交易对：{{ backtestResult.hedge.pair }}</span>
                </div>
              </el-alert>
              <div class="bt-hedge__legs">
                <div
                  v-for="leg in (backtestResult.hedge.legs || [])"
                  :key="`${leg.bot_id || 'temp'}-${leg.side}`"
                  class="bt-hedge__leg"
                >
                  <span class="bt-hedge__leg-name">{{ leg.label || leg.side }}</span>
                  <span>{{ hedgeLegTrades(leg) }} 笔</span>
                  <span :class="profitClass(hedgeLegProfit(leg))">
                    {{ hedgeLegProfitText(leg) }} USDT
                  </span>
                </div>
              </div>
              <div
                v-if="backtestResult.hedge.combo_replay"
                class="bt-hedge__replay"
              >
                <div class="bt-hedge__replay-title">
                  {{ backtestResult.hedge.combo_replay.simulated ? '联合止盈仿真' : '联合止盈回放' }}：触发 {{ backtestResult.hedge.combo_replay.trigger_count || 0 }} 次
                  <span class="bt-hedge__replay-target">
                    （目标 {{ backtestResult.hedge.combo_replay.target_profit }} USDT{{ backtestResult.hedge.combo_replay.simulated ? '' : '，已实现盈亏口径' }}）
                  </span>
                </div>
                <div
                  v-if="!(backtestResult.hedge.combo_replay.events || []).length"
                  class="bt-hedge__replay-empty"
                >
                  {{ backtestResult.hedge.combo_replay.simulated
                    ? '回测区间内组合权益未达到目标，未触发联合止盈。'
                    : '回放区间内组合已实现盈亏未达到目标，未触发联合止盈。' }}
                </div>
                <el-table
                  v-else
                  :data="backtestResult.hedge.combo_replay.events || []"
                  size="small"
                  max-height="320"
                >
                  <el-table-column label="#" width="50" align="center">
                    <template #default="{ row }">{{ row.index }}</template>
                  </el-table-column>
                  <el-table-column label="触发时间(UTC)" min-width="160">
                    <template #default="{ row }">{{ row.time }}</template>
                  </el-table-column>
                  <el-table-column label="本轮利润" width="110" align="right">
                    <template #default="{ row }">
                      <span :class="profitClass(row.round_profit)">
                        {{ Number(row.round_profit || 0).toFixed(2) }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="多腿" min-width="140">
                    <template #default="{ row }">
                      {{ (row.legs && row.legs.long && row.legs.long.current_pair) || '-' }}
                      <span class="bt-hedge__leg-state">
                        {{ row.legs && row.legs.long && row.legs.long.flat ? '空仓' : '持仓' }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="空腿" min-width="140">
                    <template #default="{ row }">
                      {{ (row.legs && row.legs.short && row.legs.short.current_pair) || '-' }}
                      <span class="bt-hedge__leg-state">
                        {{ row.legs && row.legs.short && row.legs.short.flat ? '空仓' : '持仓' }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="换币条件" width="120" align="center">
                    <template #default="{ row }">
                      <el-tag
                        :type="(row.both_flat || row.simulated) ? 'success' : 'warning'"
                        size="small"
                      >
                        {{ row.simulated ? `已换币→${row.switch_pair || '-'}` : (row.both_flat ? '可直接换币' : `强平${row.force_close_count || 0}笔`) }}
                      </el-tag>
                    </template>
                  </el-table-column>
                </el-table>
                <div class="bt-hedge__replay-note">
                  {{ backtestResult.hedge.combo_replay.note }}
                  <template v-if="backtestResult.hedge.combo_replay.truncated">
                    （事件过多，仅展示前 100 条）
                  </template>
                </div>
              </div>
            </div>

            <div class="bt-summary">
              <!-- ★ 新增：初始资金 -->
              <div class="bt-metric">
                <div class="bt-metric__label">初始资金 (USDT)</div>
                <div class="bt-metric__value bt-metric__value--neutral">
                  {{ backtestResult.summary.starting_balance?.toFixed(2) }}
                </div>
              </div>

              <!-- ★ 新增：结束资金 -->
              <div class="bt-metric">
                <div class="bt-metric__label">结束资金 (USDT)</div>
                <div class="bt-metric__value" :class="profitClass(backtestResult.summary.final_balance - backtestResult.summary.starting_balance)">
                  {{ backtestResult.summary.final_balance?.toFixed(2) }}
                </div>
              </div>

              <div class="bt-metric">
                <div class="bt-metric__label">
                  总收益 (%)
                  <el-tooltip placement="top" content="回测区间内累计收益率">
                    <el-icon class="bt-metric__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
                <div class="bt-metric__value" :class="profitClass(backtestResult.summary.total_profit_pct)">
                  {{ backtestResult.summary.total_profit_pct?.toFixed(2) }}%
                </div>
              </div>

              <div class="bt-metric">
                <div class="bt-metric__label">绝对收益 (USDT)</div>
                <div class="bt-metric__value" :class="profitClass(backtestResult.summary.absolute_profit)">
                  {{ backtestResult.summary.absolute_profit?.toFixed(2) }}
                </div>
              </div>

              <!-- 把年化移到这里，比较显眼 -->
              <div class="bt-metric">
                <div class="bt-metric__label">
                  年化收益 CAGR (%)
                  <el-tooltip placement="top" content="年化复合增长率">
                    <el-icon class="bt-metric__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
                <div class="bt-metric__value" :class="profitClass(backtestResult.summary.cagr)">
                  {{ backtestResult.summary.cagr?.toFixed(2) }}%
                </div>
              </div>

              <div class="bt-metric">
                <div class="bt-metric__label">交易次数</div>
                <div class="bt-metric__value">{{ backtestResult.summary.total_trades }}</div>
              </div>
              <div class="bt-metric">
                <div class="bt-metric__label">胜率</div>
                <div class="bt-metric__value">{{ backtestResult.summary.win_rate?.toFixed(1) }}%</div>
              </div>
              <div class="bt-metric">
                <div class="bt-metric__label">
                  最大回撤（浮盈计算） (%)
                  <el-tooltip placement="top" content="含未实现盈亏的权益曲线从峰值的最大回落">
                    <el-icon class="bt-metric__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
                <div class="bt-metric__value bt-metric__value--neutral">
                  {{ backtestResult.summary.max_drawdown?.toFixed(2) }}%
                </div>
              </div>
              <div class="bt-metric">
                <div class="bt-metric__label">
                  Sharpe（浮盈计算）
                  <el-tooltip placement="top" content="基于含未实现盈亏的权益曲线计算的风险调整后收益">
                    <el-icon class="bt-metric__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
                <div class="bt-metric__value">{{ backtestResult.summary.sharpe?.toFixed(2) }}</div>
                <div class="bt-metric__sub">
                  实盈计算: {{ backtestResult.summary.sharpe_realized?.toFixed(2) ?? '-' }}
                </div>
              </div>
              <div class="bt-metric">
                <div class="bt-metric__label">
                  Profit Factor
                  <el-tooltip placement="top" content="总盈利 / 总亏损">
                    <el-icon class="bt-metric__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
                <div class="bt-metric__value">{{ backtestResult.summary.profit_factor_infinite ? '∞' : backtestResult.summary.profit_factor?.toFixed(2) }}</div>
              </div>
              <div class="bt-metric">
                <div class="bt-metric__label">
                  Sortino（浮盈计算）
                  <el-tooltip placement="top" content="基于含未实现盈亏的权益曲线，仅考虑下行波动的风险调整收益">
                    <el-icon class="bt-metric__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
                <div class="bt-metric__value">{{ backtestResult.summary.sortino?.toFixed(2) }}</div>
                <div class="bt-metric__sub">
                  实盈计算: {{ backtestResult.summary.sortino_realized?.toFixed(2) ?? '-' }}
                </div>
              </div>
            </div>

            <div class="bt-section">
              <div class="bt-section__title">交易对</div>
              <el-table
                :data="backtestResult.pairs"
                size="small"
                class="bt-table"
                :header-cell-style="{ background: 'var(--el-fill-color-light)' }"
              >
                <el-table-column prop="pair" label="交易对" min-width="130" />
                <el-table-column prop="trades" label="笔数" width="60" align="center" />
                <el-table-column label="平均收益%" width="100" align="right">
                  <template #default="{ row }">
                    <span :class="profitClass(row.avg_profit_pct)">
                      {{ row.avg_profit_pct?.toFixed(2) }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="总收益 USDT" width="110" align="right">
                  <template #default="{ row }">
                    <span :class="profitClass(row.total_profit_usdt)">
                      {{ row.total_profit_usdt?.toFixed(2) }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column prop="avg_duration" label="平均持仓" width="130" />
                <el-table-column label="胜率" width="80" align="right">
                  <template #default="{ row }">
                    {{ row.win_rate?.toFixed(1) }}%
                  </template>
                </el-table-column>
              </el-table>
            </div>

            <div class="bt-section">
              <div class="bt-section__title">退出原因</div>
              <el-table
                :data="backtestResult.exit_reasons"
                size="small"
                class="bt-table"
                :header-cell-style="{ background: 'var(--el-fill-color-light)' }"
              >
                <el-table-column label="退出原因" min-width="140">
                  <template #default="{ row }">
                    {{ exitReasonLabel(row.reason) }}
                  </template>
                </el-table-column>
                <el-table-column prop="exits" label="笔数" width="60" align="center" />
                <el-table-column label="平均收益%" width="100" align="right">
                  <template #default="{ row }">
                    <span :class="profitClass(row.avg_profit_pct)">
                      {{ row.avg_profit_pct?.toFixed(2) }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="总收益 USDT" width="110" align="right">
                  <template #default="{ row }">
                    <span :class="profitClass(row.total_profit_usdt)">
                      {{ row.total_profit_usdt?.toFixed(2) }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column prop="avg_duration" label="平均持仓" width="130" />
                <el-table-column label="胜率" width="80" align="right">
                  <template #default="{ row }">
                    {{ row.win_rate?.toFixed(1) }}%
                  </template>
                </el-table-column>
              </el-table>
            </div>

            <div v-if="equityCurve.length" class="bt-chart">
              <div class="bt-chart__title">资金曲线（含浮动盈亏）</div>
              <svg :viewBox="`0 0 ${chartWidth} ${chartHeight}`" class="bt-chart__svg">
                <polyline
                  :points="equityCurvePoints"
                  fill="none"
                  stroke="var(--el-color-primary)"
                  stroke-width="2"
                />
              </svg>
            </div>

            <div class="bt-result-footer">
              <el-button
                type="primary"
                :icon="Download"
                :loading="downloadingReport"
                @click="handleDownloadBacktestReport"
              >
                {{ downloadingReport ? '生成中…' : '下载回测报告' }}
              </el-button>
              <el-button
                type="info"
                :icon="Download"
                :loading="downloadingLogs"
                @click="handleDownloadBacktestLogs"
              >
                {{ downloadingLogs ? '生成中…' : '下载回测日志' }}
              </el-button>
            </div>
          </div>
        </el-card>
      </div>
    </div>

    <!-- 底部保存栏 -->
    <div class="save-footer">
      <el-button
        size="large"
        :loading="downloading"
        :disabled="backtesting"
        @click="handleDownloadData"
      >
        <el-icon class="el-icon--left"><Download /></el-icon>
        {{ downloading ? '下载中…' : '下载数据' }}
      </el-button>

      <el-button
        size="large"
        :loading="backtesting"
        @click="handleBacktest"
      >
        <el-icon class="el-icon--left"><DataAnalysis /></el-icon>
        {{ backtesting ? '回测中…' : '回测' }}
      </el-button>

      <el-button
        type="primary"
        size="large"
        :loading="saving"
        @click="handleSaveAndStart"
      >
        {{ submitButtonText }}
      </el-button>
    </div>

    <GridScannerDialog
      v-model="scannerVisible"
      :direction="botBaseInfo.direction"
      :taken-pairs="takenPairsPlain"
      :initial-long="scannerTargets.long"
      :initial-short="scannerTargets.short"
      :initial-volume-top-n="scannerFilters.volumeTopN"
      :initial-mcap-top-n="scannerFilters.mcapTopN"
      :initial-accumulate="scannerAccumulate"
      @confirm="handleScannerConfirm"
    />

    <HedgeScannerDialog
      v-model="hedgeScannerVisible"
      :taken-pairs="takenPairsPlain"
      :initial-volume-top-n="scannerFilters.volumeTopN"
      :initial-mcap-top-n="scannerFilters.mcapTopN"
      @confirm="handleHedgeConfirm"
    />
  </div>
</template>

<script setup>
/* ══════════════════════════════════════════════════════════════════
 * 1. Imports
 * ══════════════════════════════════════════════════════════════════ */
import { ref, reactive, computed, onMounted, onUnmounted, watch, nextTick } from 'vue'
import { useRoute, useRouter, onBeforeRouteLeave } from 'vue-router'
import { ArrowLeft, DataAnalysis, Download, Loading, InfoFilled, Calendar, View } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useExchangeAccounts } from '@/composables/useExchangeAccounts'
import { BOT_DEFAULTS, RISK_DEFAULTS, getDirectionalDefaults } from '@/config/botDefaults.js'
import { getStrategyDef } from '@/config/strategyRegistry.js'
import {
  startBacktest,
  getBacktestProgress,
  downloadBacktestReport,
  downloadBacktestLogs,
  cancelBacktest,
  startDownload,
  getDownloadProgress,
  getJobLogs,
  cancelDownload,
  downloadData,
  listBotJobs
} from '@/api/backtest.js'
import GridScannerDialog from './GridScannerDialog.vue'
import HedgeScannerDialog from './HedgeScannerDialog.vue'
import { Aim } from '@element-plus/icons-vue'
import { useBotStore } from '@/stores/botStore.js'
import { useModeStore } from '@/stores/modeStore'
import axios from 'axios'
import { logger } from '@/utils/logger'

/* ══════════════════════════════════════════════════════════════════
 * 2. 常量 / 路由 / Store
 * ══════════════════════════════════════════════════════════════════ */
const API = 'http://localhost:9000'

const route = useRoute()
const router = useRouter()
const { createBot, updateBot, fetchBots, state: botState } = useBotStore()
const {
  accounts: allExchangeAccounts,
  defaultAccount,
  getById: getExchangeAccount,
  reload: reloadExchangeAccounts,
} = useExchangeAccounts()
const modeStore = useModeStore()
const exchangeAccounts = computed(() =>
  modeStore.isSimulation.value
    ? allExchangeAccounts.value.filter(acc => acc.isSimulation)
    : allExchangeAccounts.value.filter(acc => !acc.isSimulation)
)
const exchangeLabel = (v) => ({
  binance: 'Binance',
  okx: 'OKX',
  bybit: 'Bybit',
  kucoin: 'KuCoin',
  gate: 'Gate.io',
  huobi: 'HTX',
}[v] || v)

const pairSelectMode = ref('manual')
const scannerVisible = ref(false)
const hedgeScannerVisible = ref(false)
// 多因子扫描目标数量（随策略配置持久化，默认 0）
const scannerTargets = ref({ long: 0, short: 0 })
const cachedScannerPairs = ref([])
const cachedHedgePairs = ref([])
const manualPairs = ref([])

const scannerFilters = computed(() => {
  const config = strategyType.value === 'grid'
    ? (strategyConfig.grid || {})
    : (strategyConfig.pair_switch || {})
  return {
    volumeTopN: Math.min(2000, Math.max(0, Number(config.scanner_volume_top_n ?? 200))),
    mcapTopN: Math.min(2000, Math.max(0, Number(config.scanner_mcap_top_n ?? 200))),
  }
})

// 「累积最优」模式：每次刷新按全池分数统一排名，持仓钉住，白名单上限=最大持仓数
const scannerAccumulate = computed(() => {
  const config = strategyType.value === 'grid'
    ? (strategyConfig.grid || {})
    : (strategyConfig.pair_switch || {})
  return Boolean(config.scanner_accumulate)
})

// 注：交易方向→多因子目标数的清零 watcher 放在 botBaseInfo 声明之后注册，
// 提前注册会在 setup 求值 getter 时命中 TDZ（Cannot access 'botBaseInfo' before initialization）。


const DRY_RUN_VALUE = '__dry_run__'

const goExchangeSettings = () => {
  router.push('/settings/exchanges')
}

const normalizeTradingMode = (value) => {
  const mode = String(value || '').toLowerCase()
  return mode === 'spot' ? 'spot' : 'futures'
}

const normalizeLeverage = (value, tradingMode) => {
  if (normalizeTradingMode(tradingMode) === 'spot') return 1
  const leverage = Number(value)
  if (!Number.isFinite(leverage)) return BOT_DEFAULTS.leverage
  return Math.min(100, Math.max(1, Math.round(leverage)))
}

/* ══════════════════════════════════════════════════════════════════
 * 3. 派生状态
 * ══════════════════════════════════════════════════════════════════ */
const botId = computed(() => route.params.id)
// ★ 新增：判断当前是什么策略类型
const strategyType = computed(() => route.query.strategyType || 'dca')
const strategyDef = computed(() => getStrategyDef(strategyType.value))
// 网格策略只有手动模式限制单币，多因子模式允许多个筛选结果。
const isSinglePair = computed(() =>
  !!strategyDef.value.singlePair && pairSelectMode.value === 'manual'
)

// 对冲模式：仅网格策略可用，单币多空对冲，保存时自动创建多/空两个机器人
const isHedgeMode = computed(() =>
  pairSelectMode.value === 'hedge' && strategyType.value === 'grid'
)
// 多因子/对冲都走「智能区间 + 动态白名单」的扫描器式配置
const isScannerLikeMode = computed(() =>
  ['scanner', 'hedge'].includes(pairSelectMode.value) && ['grid', 'dca'].includes(strategyType.value)
)
const isScannerMode = computed(() =>
  pairSelectMode.value === 'scanner' && ['grid', 'dca'].includes(strategyType.value)
)

const copyFromId = computed(() => route.query.copyFrom)
const isCopy = computed(() => !!copyFromId.value)
const isEdit = computed(() => !!botId.value && !isCopy.value)

const submitButtonText = computed(() => {
  if (isEdit.value) return '保存配置'
  return '创建机器人'
})

const pageTitle = computed(() => {
  if (isEdit.value) return '编辑机器人'
  if (isCopy.value) return '复制机器人'
  return '新建机器人'
})

const gridPerGridText = computed(() => {
  if (strategyType.value !== 'grid') return ''
  const grid = strategyConfig.grid || {}
  const gridCount = Math.max(1, Number(grid.grid_count || 20))
  const capital = Number(botBaseInfo.value.capital || 0)

  // ★ 核心修改：如果是多因子模式，总资金要按最大持仓数（币种数）均摊；
  //   对冲模式拆分为多/空两个机器人，每个机器人只分到一半资金
  let capitalPerPair = capital
  if (isHedgeMode.value) {
    capitalPerPair = capital / 2
  } else if (pairSelectMode.value === 'scanner') {
    capitalPerPair = capital / Math.max(1, Number(botBaseInfo.value.maxOpenTrades || 1))
  }

  const v = capitalPerPair / gridCount

  if (!Number.isFinite(v) || v <= 0) return '—'
  return `${v.toFixed(2)} USDT`
})

// 1. 增加状态
const botStatus = ref('stopped') // 记录机器人运行状态
const hasOpenPositions = ref(false) // 记录是否有持仓

// 2. 增加判断计算属性
const isLocked = computed(() => {
  // 如果是编辑模式，且机器人运行中，且有持仓，则锁定
  return isEdit.value && botStatus.value === 'running' && hasOpenPositions.value
})
const isPairSelectionModeLocked = computed(() =>
  strategyType.value === 'grid' && isEdit.value && !isDraft.value
)

const dynamicMinGridCapital = ref(0)
const onMinCapitalChange = (val) => {
  dynamicMinGridCapital.value = Number(val) || 0
}

// 计算网格最低启动资金（UI展示与总控校验专用）
const minGridCapital = computed(() => {
  if (strategyType.value !== 'grid') return 0

  const singlePairMin = Number(dynamicMinGridCapital.value) || 0

  // ★ 核心修改：如果是多因子模式，总需求 = 单币要求 * 并发数量；
  //   对冲模式 = 多/空两个机器人各自需要一份单币最低资金
  if (pairSelectMode.value === 'scanner') {
    const maxTrades = Math.max(1, Number(botBaseInfo.value.maxOpenTrades || 1))
    return singlePairMin * maxTrades
  }
  if (isHedgeMode.value) {
    return singlePairMin * 2
  }

  return singlePairMin
})

// 3. 修改 loadBotDetail 方法，获取持仓状态
const loadBotDetail = async () => {
  const sourceId = isCopy.value ? copyFromId.value : botId.value
  if (!sourceId) return

  try {
    const { data } = await axios.get(`${API}/bots/${sourceId}`)

    // ★ 1. 记录当前机器人运行状态
    botStatus.value = data.status || 'stopped'

    /* ════════════════════════════════════════════════════════
     * ★ 以 DB 为准，校正 URL 的 strategyType
     * ════════════════════════════════════════════════════════ */
    if (!isCopy.value) {
      const realType = data.strategyType || 'dca'
      if (realType !== strategyType.value) {
        console.warn(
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

    // ★ 2. 查询是否有持仓（仅在编辑且运行中时查询）
    if (isEdit.value && botStatus.value === 'running') {
      try {
        const posRes = await axios.get(`${API}/chart/bot-positions/${sourceId}`, {
          params: { dry_run: isDryRunFromData },
        })
        const positions = posRes.data || []
        // 只要返回的数组长度大于 0，说明有持仓
        hasOpenPositions.value = positions.length > 0
      } catch (e) {
        console.warn('获取持仓状态失败', e)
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
    // DCA 多因子模式：从 longConfig/shortConfig 的 pair_switch.mode 识别
    const persistedDcaScanner = strategyType.value === 'dca' &&
      [parseCfg(data.longConfig), parseCfg(data.shortConfig)]
        .some(c => c?.pair_switch?.mode === 'scanner')
    const persistedScannerMode =
      (strategyType.value === 'grid' && !!persistedGridConfig?.grid?.smart_range_mode) ||
      persistedDcaScanner
    // 对冲模式：gridConfig.grid.hedge_mode 标记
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
      // 手动网格固定单币；多因子网格保留已选交易对的并发数。
      maxOpenTrades: strategyType.value === 'grid' && !persistedScannerMode
        ? 1
        : (data.maxOpenTrades ?? BOT_DEFAULTS.maxOpenTrades),
      direction: dir,
      exchangeAccountId: accountId,
      tradingMode: normalizeTradingMode(data.tradingMode ?? BOT_DEFAULTS.tradingMode),
      marginMode: data.marginMode ?? BOT_DEFAULTS.marginMode,
      hedgeMode: data.hedgeMode ?? true,
    }

    // ★ 自动识别是否是多因子/对冲模式
    const rawPairs = Array.isArray(data.pair) ? data.pair : (data.pair ? [data.pair] : []);
    if (persistedGridHedge) {
      // 对冲机器人：单币种，对外统一展示为「对冲」，方向固定多空双向
      pairSelectMode.value = 'hedge'
      botBaseInfo.value.pair = rawPairs.map(p => ({
        name: typeof p === 'string' ? p : p.name,
        direction: 'HEDGE'
      }))
      botBaseInfo.value.direction = 'both'
      botBaseInfo.value.maxOpenTrades = 1
      if (botBaseInfo.value.tradingMode === 'spot') {
        botBaseInfo.value.tradingMode = 'futures'
      }
      cachedHedgePairs.value = JSON.parse(JSON.stringify(botBaseInfo.value.pair))
      // 编辑时还原原始组名（去掉 -多/-空 后缀）；复制时保留空名称，避免复用原对冲组名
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
      // ★ 如果是手动模式，赋值给 manualPairs
      manualPairs.value = Array.isArray(data.pair) ? data.pair.map(p => typeof p === 'string' ? p : p.name) : []
      // ★ 手动模式下 el-select 的 option value 是字符串，pair 必须保持字符串；
      //   若保留 {name, direction} 对象，el-select 会把所有值误匹配到最后一个 option，
      //   导致已选交易对全部显示成列表最后一项（如 龙虾/USDT:USDT）
      botBaseInfo.value.pair = [...manualPairs.value]
    }

    botRisk.value = Object.fromEntries(
      Object.keys(RISK_DEFAULTS).map((key) => [
        key,
        data[key] ?? RISK_DEFAULTS[key],
      ])
    )

    /* ════════════════════════════════════════════════════════
     * ★ 网格机器人与 DCA 机器人的加载路径分叉
     * ════════════════════════════════════════════════════════ */
    const configDir = dir === 'both' ? 'long' : dir
    const raw = strategyDef.value.unwrap(data, configDir)
    if (raw) {
      deepMerge(strategyConfig, raw)
    }

    // 复制对冲机器人时断开与原对冲组的关联，保存时会生成新的 peer 关系
    if (isCopy.value && strategyConfig.grid?.hedge_mode) {
      strategyConfig.grid.hedge_peer_id = null
      strategyConfig.grid.hedge_group = ''
    }

    // ★ DCA 特有：维护 sideFields（entryRsiValue / dcaLevels）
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

    // ★ 恢复已持久化的多因子目标数量（老配置无此字段时为 0）
    const scannerCountCfg = strategyType.value === 'grid'
      ? (strategyConfig.grid || {})
      : (strategyConfig.pair_switch || {})
    scannerTargets.value = {
      long: Number(scannerCountCfg.scanner_target_long) || 0,
      short: Number(scannerCountCfg.scanner_target_short) || 0,
    }

    if (!isCopy.value) {
      updateSnapshot()
    }
  } catch (e) {
    console.error(e)
    ElMessage.error('加载机器人配置失败')
    router.push({ name: 'BotList' })
  }
}

/* ══════════════════════════════════════════════════════════════════
 * 4. 回测区间：纯函数 + 常量
 * ══════════════════════════════════════════════════════════════════ */
const STORAGE_KEY = 'backtest_range_v1'
const STORAGE_KEY_NEW = 'backtest_range_new_v1'

function defaultRange() {
  const end = new Date()
  const start = new Date()
  start.setDate(end.getDate() - 60)
  const fmt = (d) => {
    const y = d.getFullYear()
    const m = String(d.getMonth() + 1).padStart(2, '0')
    const day = String(d.getDate()).padStart(2, '0')
    return `${y}${m}${day}`
  }
  return [fmt(start), fmt(end)]
}

function loadSavedRange(id) {
  try {
    const key = id ? `${STORAGE_KEY}_${id}` : STORAGE_KEY_NEW
    const raw = localStorage.getItem(key)
    if (!raw) return null
    const arr = JSON.parse(raw)
    if (
      Array.isArray(arr) &&
      arr.length === 2 &&
      typeof arr[0] === 'string' &&
      typeof arr[1] === 'string'
    ) {
      return arr
    }
  } catch (e) {
    console.warn('[backtest] load saved range failed:', e)
  }
  return null
}

function saveRange(id, range) {
  if (!Array.isArray(range) || range.length !== 2) return
  try {
    const key = id ? `${STORAGE_KEY}_${id}` : STORAGE_KEY_NEW
    localStorage.setItem(key, JSON.stringify(range))
  } catch (e) {
    console.warn('[backtest] save range failed:', e)
  }
}

function parseYYYYMMDD(s) {
  if (typeof s !== 'string' || s.length !== 8) return null
  const y = Number(s.slice(0, 4))
  const m = Number(s.slice(4, 6)) - 1
  const d = Number(s.slice(6, 8))
  return new Date(y, m, d)
}

/* ══════════════════════════════════════════════════════════════════
 * 5. 回测区间 refs
 * ══════════════════════════════════════════════════════════════════ */
const rangePreset = ref('60')
const currentBotIdForStorage = computed(() => botId.value || null)

const backtestRange = ref(
  loadSavedRange(currentBotIdForStorage.value) || defaultRange()
)

const customStart = ref('')
const customEnd = ref('')

/* ══════════════════════════════════════════════════════════════════
 * 6. 回测区间 computed / watch / 事件
 * ══════════════════════════════════════════════════════════════════ */
const displayRange = computed(() => {
  const r = backtestRange.value
  if (!Array.isArray(r) || r.length !== 2) return '未选择'

  const fmt = (s) => {
    if (typeof s === 'string' && s.length === 8) {
      return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`
    }
    try {
      const d = new Date(s)
      return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
    } catch {
      return String(s)
    }
  }
  return `${fmt(r[0])} ~ ${fmt(r[1])}`
})

watch(
  backtestRange,
  (val) => {
    if (Array.isArray(val) && val.length === 2) {
      customStart.value = val[0]
      customEnd.value = val[1]
    }
  },
  { immediate: true }
)

const onBacktestRangeChange = (val) => {
  const next = val || defaultRange()
  backtestRange.value = next
  saveRange(currentBotIdForStorage.value, next)
}

const onCustomDateChange = () => {
  if (!customStart.value || !customEnd.value) return

  if (Number(customStart.value) > Number(customEnd.value)) {
    const tmp = customStart.value
    customStart.value = customEnd.value
    customEnd.value = tmp
  }

  backtestRange.value = [customStart.value, customEnd.value]
  onBacktestRangeChange(backtestRange.value)
}

const onPresetChange = (val) => {
  if (val === 'custom') {
    if (!customStart.value || !customEnd.value) {
      customStart.value = backtestRange.value?.[0] || ''
      customEnd.value = backtestRange.value?.[1] || ''
    }
    return
  }

  const days = Number(val)
  if (!Number.isFinite(days) || days <= 0) return

  const end = new Date()
  const start = new Date()
  start.setDate(end.getDate() - days)

  const fmt = (d) => {
    const y = d.getFullYear()
    const m = String(d.getMonth() + 1).padStart(2, '0')
    const day = String(d.getDate()).padStart(2, '0')
    return `${y}${m}${day}`
  }

  const range = [fmt(start), fmt(end)]
  backtestRange.value = range
  onBacktestRangeChange(range)
}

const disabledStartDate = (date) => {
  if (date.getTime() > Date.now()) return true

  if (customEnd.value) {
    const end = parseYYYYMMDD(customEnd.value)
    if (end) {
      const d = new Date(date.getFullYear(), date.getMonth(), date.getDate())
      return d.getTime() > end.getTime()
    }
  }
  return false
}

const disabledEndDate = (date) => {
  if (date.getTime() > Date.now()) return true

  if (customStart.value) {
    const start = parseYYYYMMDD(customStart.value)
    if (start) {
      const d = new Date(date.getFullYear(), date.getMonth(), date.getDate())
      return d.getTime() < start.getTime()
    }
  }
  return false
}

const inferPresetFromRange = () => {
  const r = backtestRange.value
  if (!Array.isArray(r) || r.length !== 2) {
    rangePreset.value = '60'
    return
  }

  const [startStr, endStr] = r
  const end = new Date()
  const today = `${end.getFullYear()}${String(end.getMonth() + 1).padStart(2, '0')}${String(end.getDate()).padStart(2, '0')}`

  if (endStr !== today) {
    rangePreset.value = 'custom'
    return
  }

  const startDate = parseYYYYMMDD(startStr)
  const endDate = parseYYYYMMDD(endStr)
  if (!startDate || !endDate) {
    rangePreset.value = 'custom'
    return
  }

  const days = Math.round((endDate - startDate) / (1000 * 60 * 60 * 24))
  const presets = [7, 30, 60, 90, 180, 365]
  rangePreset.value = presets.includes(days) ? String(days) : 'custom'
}

/* ══════════════════════════════════════════════════════════════════
 * 7. 基础业务状态
 * ══════════════════════════════════════════════════════════════════ */
const botBaseInfo = ref({
  name: '',
  pair: [],
  ...BOT_DEFAULTS,
  capital: modeStore.isSimulation.value ? BOT_DEFAULTS.capital : null,
  direction: 'long',
  exchangeAccountId: modeStore.isSimulation.value ? DRY_RUN_VALUE : null,
})

const loadedDryRun = ref(null)

/* ★ 编辑/复制时以机器人保存的 dryRun 为准，不能用空账户 ID 推断模式 */
const isDryRun = computed(() => {
  if (!isEdit.value && !isCopy.value) return modeStore.isSimulation.value
  if (loadedDryRun.value !== null) return loadedDryRun.value
  const v = botBaseInfo.value.exchangeAccountId
  return v === DRY_RUN_VALUE
})

const isDraft = ref(false)

const botRisk = ref({
  ...RISK_DEFAULTS,
})

// ★ 单一配置对象（网格/DCA/未来类型共用）
const strategyConfig = reactive(strategyDef.value.defaultConfig('long'))

// ★ 兼容旧命名（DCA 特有的 amount_mode、currentConfig.entry 等仍在用）
const currentConfig = computed(() => strategyConfig)
const currentStrategy = computed(() => strategyConfig)

// 交易方向单选（做多/做空）时，多因子目标数只保留该方向，反方向清零并同步落库字段，
// 避免面板隐藏后旧目标数仍被保存/校验/后端扫描读到。
// ⚠️ 必须注册在 botBaseInfo/strategyConfig 声明之后：watch getter 在 setup 期立即求值，
// 提前注册会命中 const TDZ（Cannot access 'botBaseInfo' before initialization）。
watch(
  () => botBaseInfo.value.direction,
  (dir) => {
    if (dir === 'long') scannerTargets.value.short = 0
    else if (dir === 'short') scannerTargets.value.long = 0
    else return
    const zeroed = dir === 'long' ? 'scanner_target_short' : 'scanner_target_long'
    if (strategyConfig.grid) strategyConfig.grid[zeroed] = 0
    if (strategyConfig.pair_switch) strategyConfig.pair_switch[zeroed] = 0
  },
)

const pairOptions = ref([])
const pairLoading = ref(false)

// 同方向占用：已有非草稿机器人占用的 (交易对,方向) 在手动选币中灰化禁选；编辑时排除自身
const takenPairSides = computed(() => {
  const map = new Map()
  const selfId = botId.value ? Number(botId.value) : null
  for (const b of botState.bots || []) {
    if (b.status === 'draft') continue
    if (isEdit.value && selfId != null && Number(b.id) === selfId) continue
    for (const item of b.pair || []) {
      const name = typeof item === 'string' ? item : item?.name
      if (!name) continue
      const sides = new Set(map.get(name) || [])
      const dir = typeof item === 'object' ? String(item.direction || '').toUpperCase() : ''
      if (dir === 'LONG') sides.add('long')
      else if (dir === 'SHORT') sides.add('short')
      else {
        if (b.enableLong) sides.add('long')
        if (b.enableShort) sides.add('short')
      }
      map.set(name, sides)
    }
  }
  return map
})
// 模板绑定专用：computed 在模板自动解包，Map 需转普通对象给弹窗 prop
const takenPairsPlain = computed(() => Object.fromEntries([...takenPairSides.value].map(([k, v]) => [k, [...v]])))
const currentSides = computed(() => {
  if (isHedgeMode.value) return ['long', 'short']
  const d = botBaseInfo.value.direction
  return d === 'both' ? ['long', 'short'] : [d]
})
const isPairTaken = (name) => {
  const taken = takenPairSides.value.get(name)
  return !!taken && currentSides.value.some(s => taken.has(s))
}
const pairTakenHint = (name) => {
  const taken = takenPairSides.value.get(name)
  if (!taken) return ''
  return currentSides.value.filter(s => taken.has(s)).map(s => s === 'long' ? '做多' : '做空').join('/')
}
// 对冲模式需多+空均空闲才可选；普通模式按当前方向判断
const pairOptionTaken = (name) => {
  if (isHedgeMode.value) {
    const taken = takenPairSides.value.get(name)
    return !!taken && taken.size > 0
  }
  return isPairTaken(name)
}
const pairOptionLabel = (name) => pairOptionTaken(name) ? `${name}（已有${pairTakenHint(name) || '同方向'}机器人·禁选）` : name
const liveAvailableBalance = ref(null)
const liveBalanceLoading = ref(false)
const capitalMin = computed(() => {
  if (isDryRun.value) return 1
  const balance = Number(liveAvailableBalance.value)
  return Number.isFinite(balance) && balance < 1 ? 0 : 1
})
const capitalMax = computed(() => {
  if (isDryRun.value) return undefined
  const balance = Number(liveAvailableBalance.value)
  // 如果余额小于 1，就不要限制最大值了，允许用户手动输入测试
  return Number.isFinite(balance) && balance >= 1 ? balance : undefined
})

const loadLiveBalance = async () => {
  liveAvailableBalance.value = null
  // 如果是模拟盘直接返回
  if (isDryRun.value) return

  // ★ 核心修改：如果是编辑已保存的实盘机器人，不需要去重新获取可用余额限制，
  // 直接保留数据库里的资金即可。
  if (isEdit.value && !isDraft.value) {
    return
  }

  botBaseInfo.value.capital = null
  const account = getExchangeAccount(botBaseInfo.value.exchangeAccountId)
  if (!account?.apiKey || !account?.apiSecret) return

  liveBalanceLoading.value = true
  try {
    const { data } = await axios.post(`${API}/exchange/balance`, {
      exchange: account.exchange,
      apiKey: account.apiKey,
      apiSecret: account.apiSecret,
      passphrase: account.passphrase || '',
      tradingMode: botBaseInfo.value.tradingMode,
    })
    liveAvailableBalance.value = Number(data.free || 0)

    // ★ 优化：如果是新建草稿，拉到余额后自动填满最大资金
    if (isDraft.value && liveAvailableBalance.value > 0) {
      botBaseInfo.value.capital = liveAvailableBalance.value
    }
  } catch (e) {
    liveAvailableBalance.value = null
    ElMessage.error(e?.response?.data?.detail || '获取交易所可用资金失败')
  } finally {
    liveBalanceLoading.value = false
  }
}

watch(
  [modeStore.mode, () => botBaseInfo.value.exchangeAccountId, () => botBaseInfo.value.tradingMode],
  async () => {
    // ★ 核心修复 1：如果页面还没加载完，绝对不执行重置资金的逻辑
    if (!isInitialLoaded.value) return

    // ★ 核心修复 2：只有当它是「新建草稿」时，才需要重置资金并重新拉取
    // 只要 !isDraft.value 说明是已保存的配置，坚决不动它的资金！
    if (!isDryRun.value && isDraft.value) {
      botBaseInfo.value.capital = null
      await loadLiveBalance()
    }
  }
)

const saving = ref(false)
const saved = ref(false)
const downloading = ref(false)

const downloadJobId = ref(null)
const downloadStage = ref('')
const downloadPercent = ref(0)
const downloadElapsed = ref(0)
const downloadProgressCurrent = ref(0)
const downloadProgressTotal = ref(0)
const downloadLogsVisible = ref(false)
const downloadLogText = ref('')
const downloadLogCursor = ref(0)
const downloadLogPanel = ref(null)
let downloadLogFetchInFlight = false
let downloadPollTimer = null
let downloadElapsedTimer = null
let downloadPollToken = 0
let downloadPollAbort = null
const DOWNLOAD_POLL_INTERVAL = 1200
const DOWNLOAD_POLL_MAX_INTERVAL = 8000
// 用户最后一次手动滚动日志的时间戳（毫秒），用于控制自动滚动
let lastDownloadLogUserScroll = 0
let lastBacktestLogUserScroll = 0
const LOG_AUTO_SCROLL_DELAY = 10000 // 10 秒无用户滚动才自动滚到底部

const backtestLogsVisible = ref(false)
const backtestLogText = ref('')
const backtestLogCursor = ref(0)
const backtestLogPanel = ref(null)
let backtestLogFetchInFlight = false

const fetchJobLogs = async (id, jobId, kind) => {
  const isDownload = kind === 'download'
  if (isDownload ? downloadLogFetchInFlight : backtestLogFetchInFlight) return
  if (isDownload) downloadLogFetchInFlight = true
  else backtestLogFetchInFlight = true
  try {
    const cursor = isDownload
      ? downloadLogCursor.value
      : backtestLogCursor.value
    const data = await getJobLogs(id, jobId, cursor)
    if (isDownload) {
      downloadLogCursor.value = data.cursor
      downloadLogText.value += data.lines || ''
      await nextTick()
      if (downloadLogPanel.value) {
        // 仅当用户 10 秒内没有手动滚动时才自动滚到底部
        const now = Date.now()
        if (now - lastDownloadLogUserScroll > LOG_AUTO_SCROLL_DELAY) {
          downloadLogPanel.value.scrollTop = downloadLogPanel.value.scrollHeight
        }
      }
    } else {
      backtestLogCursor.value = data.cursor
      backtestLogText.value += data.lines || ''
      await nextTick()
      if (backtestLogPanel.value) {
        const now = Date.now()
        if (now - lastBacktestLogUserScroll > LOG_AUTO_SCROLL_DELAY) {
          backtestLogPanel.value.scrollTop = backtestLogPanel.value.scrollHeight
        }
      }
    }
  } finally {
    if (isDownload) downloadLogFetchInFlight = false
    else backtestLogFetchInFlight = false
  }
}

// 日志面板滚动事件：记录用户最后一次手动滚动时间
const handleDownloadLogScroll = () => {
  lastDownloadLogUserScroll = Date.now()
}
const handleBacktestLogScroll = () => {
  lastBacktestLogUserScroll = Date.now()
}

const toggleDownloadLogs = async () => {
  downloadLogsVisible.value = !downloadLogsVisible.value
  if (downloadLogsVisible.value && botId.value && downloadJobId.value) {
    downloadLogCursor.value = 0
    downloadLogText.value = ''
    lastDownloadLogUserScroll = 0 // 重置滚动时间，首次加载自动滚到底部
    try {
      await fetchJobLogs(botId.value, downloadJobId.value, 'download')
    } catch (e) {
      console.error('[download log fetch] failed', e)
      ElMessage.warning('日志加载失败，请稍后重试')
    }
  }
}

const toggleBacktestLogs = async () => {
  backtestLogsVisible.value = !backtestLogsVisible.value
  if (backtestLogsVisible.value && botId.value && backtestJobId.value) {
    backtestLogCursor.value = 0
    backtestLogText.value = ''
    lastBacktestLogUserScroll = 0 // 重置滚动时间，首次加载自动滚到底部
    try {
      await fetchJobLogs(botId.value, backtestJobId.value, 'backtest')
    } catch (e) {
      console.error('[backtest log fetch] failed', e)
      ElMessage.warning('日志加载失败，请稍后重试')
    }
  }
}

const clearDownloadTimers = () => {
  downloadPollToken += 1
  if (downloadPollTimer) {
    clearTimeout(downloadPollTimer)
    downloadPollTimer = null
  }
  if (downloadElapsedTimer) {
    clearInterval(downloadElapsedTimer)
    downloadElapsedTimer = null
  }
  if (downloadPollAbort) {
    downloadPollAbort.abort()
    downloadPollAbort = null
  }
}

const startDownloadPolling = (id, jobId) => {
  clearDownloadTimers()
  const token = downloadPollToken
  let delay = DOWNLOAD_POLL_INTERVAL

  const poll = async () => {
    if (token !== downloadPollToken) return
    const controller = new AbortController()
    downloadPollAbort = controller
    try {
      const res = await getDownloadProgress(id, jobId, { signal: controller.signal })
      if (token !== downloadPollToken) return
      const data = res?.data || res
      delay = DOWNLOAD_POLL_INTERVAL

      downloadStage.value = data.stage || ''
      if (typeof data.percent === 'number') {
        downloadPercent.value = data.percent
      }
      if (typeof data.elapsed === 'number') {
        downloadElapsed.value = data.elapsed
      }
      downloadProgressCurrent.value = data.progress_current || 0
      downloadProgressTotal.value = data.progress_total || 0
      const downloadFinished = ['success', 'failed', 'cancelled'].includes(data.status)
      if (downloadLogsVisible.value || downloadFinished) {
        if (downloadFinished && !downloadLogText.value) {
          downloadLogCursor.value = 0
        }
        try {
          await fetchJobLogs(id, jobId, 'download')
        } catch (e) {
          console.error('[download log polling] failed', e)
        }
      }

      if (downloadFinished) {
        clearDownloadTimers()
        downloading.value = false
        clearJobId('download', id)

        if (data.status === 'success') {
          downloadPercent.value = 100
          const r = data.result || {}
          if (r.skipped) {
            ElMessage.success(r.message || '数据已下载')
          } else if (typeof r.candidate_count === 'number') {
            const coverageMessage =
              `候选市场 ${r.candidate_count} 个，4h 数据可用 ${r.available_4h_count || 0} 个；` +
              `历史入选并集 ${r.selected_union_count || 0} 个，资金费率缺失 ${r.missing_funding_count || 0} 个；交易周期文件 ` +
              `${r.trading_files_completed || 0}/${r.trading_files || 0}`
            const incomplete =
              (r.missing_4h_count || 0) > 0 ||
              (r.missing_funding_count || 0) > 0 ||
              (r.trading_files_completed || 0) < (r.trading_files || 0)
            ElMessage[incomplete ? 'warning' : 'success']({
              message: coverageMessage,
              duration: 8000,
              showClose: true,
            })
          } else {
            // ★ 修改点：展示后端返回的具体时间范围
            if (r.message && r.message.includes('实际可用数据区间')) {
                ElMessage.warning({
                    message: r.message,
                    duration: 8000,
                    showClose: true
                })
            } else {
                ElMessage.success(`数据下载完成，耗时 ${formatElapsed(downloadElapsed.value)}`)
            }
          }
        } else if (data.status === 'failed') {
          ElMessage.error(data.error || '下载失败，请展开日志查看详细原因')
        } else if (data.status === 'cancelled') {
          ElMessage.info('下载已取消')
        }
        return
      }
    } catch (e) {
      if (token !== downloadPollToken || axios.isCancel(e)) return
      console.error('[download polling] failed', e)

      // 任务不存在（后端重启或 job 已过期），停止轮询并清理状态
      if (e?.response?.status === 404) {
        clearDownloadTimers()
        downloading.value = false
        clearJobId('download', id)
        downloadJobId.value = null
        ElMessage.warning('下载任务不存在或已丢失（后端可能已重启），请重新发起下载')
        return
      }

      delay = Math.min(Math.round(delay * 1.5), DOWNLOAD_POLL_MAX_INTERVAL)
    } finally {
      if (downloadPollAbort === controller) downloadPollAbort = null
    }

    if (token !== downloadPollToken) return
    downloadPollTimer = setTimeout(poll, delay)
  }

  downloadPollTimer = setTimeout(poll, 0)
}

/* ══════════════════════════════════════════════════════════════════
 * 7.5 任务恢复（页面刷新后恢复运行中的下载/回测）
 * ══════════════════════════════════════════════════════════════════ */
const JOB_STORAGE_PREFIX = 'freqhedge_job_'

function saveJobId(kind, id, jobId) {
  if (!id || !jobId) return
  try {
    sessionStorage.setItem(`${JOB_STORAGE_PREFIX}${kind}_${id}`, jobId)
  } catch (e) {
    console.warn('[job storage] save failed', e)
  }
}

function loadJobId(kind, id) {
  if (!id) return null
  try {
    return sessionStorage.getItem(`${JOB_STORAGE_PREFIX}${kind}_${id}`)
  } catch (e) {
    return null
  }
}

function clearJobId(kind, id) {
  if (!id) return
  try {
    sessionStorage.removeItem(`${JOB_STORAGE_PREFIX}${kind}_${id}`)
  } catch (e) {
    // ignore
  }
}

/**
 * 页面加载或切换 bot 时，查询后端是否有正在运行的任务并恢复轮询。
 * 优先使用 API 查询，sessionStorage 仅作兜底。
 */
const restoreActiveJobs = async () => {
  const id = botId.value
  if (!id) return

  let apiOk = false
  try {
    const result = await listBotJobs(id)
    apiOk = true
    const jobs = result?.jobs || []
    let foundDownload = false
    let foundBacktest = false
    // 最近已完成任务（后端保留 30 分钟）：只认领 jobId 供「查看上次日志」，不启动轮询、不覆盖进行中任务
    const latestFinished = { download: null, backtest: null }

    for (const job of jobs) {
      if (job.status !== 'running' && job.status !== 'pending') {
        const kind = job.kind === 'download' ? 'download' : 'backtest'
        if (!latestFinished[kind]) latestFinished[kind] = job.job_id
        continue
      }

      if (job.kind === 'download') {
        foundDownload = true
        if (!(downloading.value && downloadJobId.value === job.job_id)) {
          downloadJobId.value = job.job_id
          downloading.value = true
          downloadStage.value = job.stage || ''
          downloadPercent.value = job.percent || 0
          downloadProgressCurrent.value = job.progress_current || 0
          downloadProgressTotal.value = job.progress_total || 0
          saveJobId('download', id, job.job_id)
          startDownloadPolling(id, job.job_id)
          logger.log('[restore] 恢复下载任务', job.job_id)
        }
      } else if (job.kind === 'backtest') {
        foundBacktest = true
        if (!(backtesting.value && backtestJobId.value === job.job_id)) {
          backtestJobId.value = job.job_id
          backtesting.value = true
          backtestStage.value = job.stage || ''
          backtestPercent.value = job.percent || 0
          saveJobId('backtest', id, job.job_id)
          startPolling(id, job.job_id)
          logger.log('[restore] 恢复回测任务', job.job_id)
        }
      }
    }

    // 无运行任务时改认领最近完成任务（否则刷新后 toggleBacktestLogs 因 jobId 为空失效）
    if (!foundDownload) {
      if (latestFinished.download && !downloading.value) {
        downloadJobId.value = latestFinished.download
        saveJobId('download', id, latestFinished.download)
      } else {
        clearJobId('download', id)
        if (!downloading.value) downloadJobId.value = null
      }
    }
    if (!foundBacktest) {
      if (latestFinished.backtest && !backtesting.value) {
        backtestJobId.value = latestFinished.backtest
        saveJobId('backtest', id, latestFinished.backtest)
      } else {
        clearJobId('backtest', id)
        if (!backtesting.value) backtestJobId.value = null
      }
    }
  } catch (e) {
    console.warn('[restore jobs] API 查询失败，尝试 sessionStorage 兜底', e)
    // API 不可用时，用 sessionStorage 中的 job_id 兜底恢复
    if (!apiOk) {
      const savedDownloadJobId = loadJobId('download', id)
      if (savedDownloadJobId && !downloading.value) {
        downloadJobId.value = savedDownloadJobId
        downloading.value = true
        startDownloadPolling(id, savedDownloadJobId)
        logger.log('[restore] sessionStorage 恢复下载任务', savedDownloadJobId)
      }
      const savedBacktestJobId = loadJobId('backtest', id)
      if (savedBacktestJobId && !backtesting.value) {
        backtestJobId.value = savedBacktestJobId
        backtesting.value = true
        startPolling(id, savedBacktestJobId)
        logger.log('[restore] sessionStorage 恢复回测任务', savedBacktestJobId)
      }
    }
  }
}

const loaded = ref(false)
const isInitialLoaded = ref(false)

/* ══════════════════════════════════════════════════════════════════
 * 8. 方向相关字段
 * ══════════════════════════════════════════════════════════════════ */
const sideFields = reactive({
  long: { entryRsiValue: getDirectionalDefaults('long').entryRsiValue, dcaLevels: [] },
  short: { entryRsiValue: getDirectionalDefaults('short').entryRsiValue, dcaLevels: [] },
})

const defaultRsiLimit = (dir) => getDirectionalDefaults(dir).rsiLimit
const defaultJLimit = (dir) => getDirectionalDefaults(dir).jLimit
const defaultEntryRsi = (dir) => getDirectionalDefaults(dir).entryRsiValue

/* ══════════════════════════════════════════════════════════════════
 * 9. 工具函数
 * ══════════════════════════════════════════════════════════════════ */
function debounce(fn, wait = 600) {
  let t = null
  return (...args) => {
    if (t) clearTimeout(t)
    t = setTimeout(() => fn(...args), wait)
  }
}

const parseCfg = (v) => {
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

const deepMerge = (target, source) => {
  if (!source || typeof source !== 'object') return target
  for (const key of Object.keys(source)) {
    const sv = source[key]
    const tv = target[key]
    if (
      sv &&
      typeof sv === 'object' &&
      !Array.isArray(sv) &&
      tv &&
      typeof tv === 'object' &&
      !Array.isArray(tv)
    ) {
      deepMerge(tv, sv)
    } else {
      target[key] = sv
    }
  }
  return target
}

const stableStringify = (obj) => {
  if (obj === null || typeof obj !== 'object') return JSON.stringify(obj)
  if (Array.isArray(obj)) {
    return '[' + obj.map(stableStringify).join(',') + ']'
  }
  const keys = Object.keys(obj).sort()
  return '{' + keys.map(k => JSON.stringify(k) + ':' + stableStringify(obj[k])).join(',') + '}'
}

const profitClass = (val) => {
  if (val > 0) return 'is-profit'
  if (val < 0) return 'is-loss'
  return ''
}

const formatElapsed = (sec) => {
  const s = Number(sec) || 0
  if (s < 60) return `${s.toFixed(1)}s`
  const m = Math.floor(s / 60)
  const r = (s % 60).toFixed(0)
  return `${m}m ${r}s`
}

/**
 * 退出原因枚举 → 中文标签
 * 对应后端 DcaTpBotBase 里 order_filled / custom_exit 写入的 tag
 */
const exitReasonLabel = (reason) => {
  if (!reason) return '-'
  const s = String(reason)

  if (s === 'stop_loss') return 'ROI 止损'
  if (s === 'time_stop') return '时间止损'

  // ★ 新增：网格相关
  if (s === 'grid_stop_lower') return '网格跌破下沿'
  if (s === 'grid_stop_upper') return '网格涨破上沿'
  if (s === 'grid_pair_tp') return '单币止盈全平'
  if (s.startsWith('grid_reduce_lv')) return `网格减仓 格${s.slice(14)}`
  if (s.startsWith('grid_add_lv')) return `网格加仓 格${s.slice(11)}`
  if (s.startsWith('grid_tp_lv')) return `网格止盈 格${s.slice(10)}`

  if (s.startsWith('tp_afterDCA')) return 'DCA 后止盈'
  if (s.startsWith('tp_')) return 'ROI 止盈'
  if (s.startsWith('dca_u=')) return `DCA 第 ${s.slice(6)} 层`
  if (s.startsWith('dca')) return 'DCA 加仓'
  if (s.startsWith('trend_add')) return '趋势加仓'
  if (s.startsWith('kdj_reduce')) return 'KDJ 减仓'
  if (s.startsWith('rebuy_')) return '浮盈回补'
  return s
}

/* ══════════════════════════════════════════════════════════════════
 * 10. Payload 构造 / 快照
 * ══════════════════════════════════════════════════════════════════ */
const buildPayload = () => {
  const dir = botBaseInfo.value.direction
  const acct = getExchangeAccount(botBaseInfo.value.exchangeAccountId)
  const dryRun = isDryRun.value

  // ★ 核心修复：先补齐多因子标识，再构造基础配置
  // 对冲模式复用多因子的「智能区间 + 动态白名单」机制，但 pairSelectionMode 单独标记
  const isGridScanner = ['scanner', 'hedge'].includes(pairSelectMode.value) && strategyType.value === 'grid'

  // ★ DCA 多因子模式：把选币模式写进策略配置，并强制止盈全平（保证换币时仓位清零）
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

  // 网格成交模式归一化：classic 强制 tp=0；scalping/follow 必须有正百分比。
  // 放在 buildPayload 内可覆盖自动同步、保存、对冲双腿和回测前的配置。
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
      if (botBaseInfo.value.pair.length === 0) {
        strategyConfig.grid.dynamic_whitelist = true
        if (!(Number(strategyConfig.grid.dynamic_whitelist_interval_hours) > 0)) {
          strategyConfig.grid.dynamic_whitelist_interval_hours = 2
        }
      }
      // 多因子模式下清空绝对上下限（后端会动态计算）
      strategyConfig.grid.lower_price = 0
      strategyConfig.grid.upper_price = 0
      // ★ 必须确保 smart_range_mode 存在，否则后端判定不是 scanner
      if (!strategyConfig.grid.smart_range_mode) {
        strategyConfig.grid.smart_range_mode = 'moderate'
      }
    }
  } else if (strategyConfig.grid) {
    // ★ 手动网格模式下，清掉 smart_range_mode，避免误判
    strategyConfig.grid.scanner_enabled = false
    delete strategyConfig.grid.smart_range_mode
    // ★ 手动模式必须彻底关闭动态白名单：否则从多因子/对冲切过来后，
    //   旧的 grid_whitelist_state/扫描锁会让手动币被拦在门外，定时器还会自动换币。
    strategyConfig.grid.dynamic_whitelist = false
    strategyConfig.grid.dynamic_whitelist_interval_hours = 0
    // ★ 手动模式不支持单币止盈（与机器人风控止盈重复），强制关闭；
    //   手动模式单币运行，也不需要全部持仓占用率限制
    if (strategyConfig.grid.pair_tp_enabled) {
      strategyConfig.grid.pair_tp_enabled = false
    }
    if (strategyConfig.grid.total_margin_limit_enable) {
      strategyConfig.grid.total_margin_limit_enable = false
    }
    // ★ 手动模式不禁用自适应区间，用户可自由选择
  }

  if (pairSelectMode.value === 'hedge' && strategyConfig.grid) {
    strategyConfig.grid.dynamic_whitelist = true
    strategyConfig.grid.pair_tp_enabled = false
    strategyConfig.grid.total_margin_limit_enable = false
    if (strategyConfig.grid.hedge_joint_switch == null) {
      strategyConfig.grid.hedge_joint_switch = false
    }
  }

  // ★ 非对冲模式清除对冲标记（含从对冲切走），避免后端误判
  if (strategyConfig.grid && pairSelectMode.value !== 'hedge') {
    strategyConfig.grid.hedge_mode = false
    delete strategyConfig.grid.hedge_side
    delete strategyConfig.grid.hedge_group
    delete strategyConfig.grid.hedge_peer_id
    delete strategyConfig.grid.hedge_joint_switch
  }

  // ★ 计算 stakeAmount（带兜底）
  let stakeAmount = Number(botBaseInfo.value.stakeAmount) || 0
  if (strategyType.value === 'grid') {
    const grid = strategyConfig.grid || {}
    const gridCount = Math.max(1, Number(grid.grid_count) || 20)
    const capital = Number(botBaseInfo.value.capital) || 0
    // ★ 多因子模式下，每格金额 = 总资金 / (并发数 * 网格数)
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

  // 多因子最大持仓数独立于当前筛选出的交易对数量
  const maxOpenTrades = Math.max(1, Number(botBaseInfo.value.maxOpenTrades) || 1)

  // ★ 资金兜底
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
    exchangeAccount: acct ? {
      exchange: acct.exchange,
      apiKey: dryRun ? '' : acct.apiKey,
      apiSecret: dryRun ? '' : acct.apiSecret,
      passphrase: dryRun ? '' : (acct.passphrase || ''),
    } : null,
    tradingMode: botBaseInfo.value.tradingMode,
    marginMode: botBaseInfo.value.marginMode,
    strategyType: strategyType.value,
    // ★ 关键：多因子/对冲模式必须传对应标识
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

/**
 * 对冲模式：由一份主配置构造「名称-多」「名称-空」两个独立机器人 payload。
 * - 资金对半分，maxOpenTrades=1，pairSelectionMode='hedge'
 * - grid.hedge_mode/hedge_side/hedge_group/hedge_peer_id 标记对冲组
 * - 破位止损开关按多头语义配置，映射到各自方向的止损位
 */
const buildHedgePayloads = () => {
  if (!isHedgeMode.value) return null
  const tpl = JSON.parse(JSON.stringify(buildPayload()))
  const grid = tpl?.gridConfig?.grid
  if (!grid) return null

  const group = String(botBaseInfo.value.name || '').trim() || 'hedge'
  const pairName = botBaseInfo.value.pair?.[0]?.name || botBaseInfo.value.pair?.[0] || ''
  const halfCapital = (Number(botBaseInfo.value.capital) || 0) / 2
  const gridCount = Math.max(1, Number(grid.grid_count) || 20)
  // UI 上破位止损开关随面板方向变化：编辑空头机器人时操作的是 stop_above_upper
  const ownSide = grid.hedge_side === 'short' ? 'short' : 'long'
  const stopVal = ownSide === 'short' ? !!grid.stop_above_upper : !!grid.stop_below_lower
  const peerId = isCopy.value ? null : (grid.hedge_peer_id ?? null)

  const mk = (side) => {
    const p = JSON.parse(JSON.stringify(tpl))
    const g = p.gridConfig.grid
    p.base.name = `${group}-${side === 'long' ? '多' : '空'}`
    p.base.pair = pairName ? [pairName] : []
    p.base.capital = halfCapital
    p.base.stakeAmount = halfCapital / gridCount
    p.base.maxOpenTrades = 1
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
    if (g.hedge_joint_switch == null) g.hedge_joint_switch = false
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

// 统一快照：对冲模式快照的是「多/空两个 payload」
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

const savedPayload = ref(null)

const updateSnapshot = () => {
  try {
    const snap = currentPayloadSnapshot()
    savedPayload.value = JSON.parse(JSON.stringify(snap))
  } catch (e) {
    console.warn('[updateSnapshot] failed', e)
    savedPayload.value = null
  }
}

const hasChanges = () => {
  if (!savedPayload.value) return true
  try {
    return stableStringify(currentPayloadSnapshot()) !== stableStringify(savedPayload.value)
  } catch (e) {
    console.warn('[hasChanges] failed', e)
    return true
  }
}

/* ══════════════════════════════════════════════════════════════════
 * 11. 校验 / 保存 / 回滚
 * ══════════════════════════════════════════════════════════════════ */
const validate = () => {
  if (!botBaseInfo.value.name) {
    ElMessage.warning('请输入机器人名称')
    return false
  }
  if (!botBaseInfo.value.pair?.length && pairSelectMode.value !== 'scanner') {
    ElMessage.warning('请至少选择一个交易对')
    return false
  }
  if (pairSelectMode.value === 'scanner' && !scannerAccumulate.value) {
    const longTarget = Number(scannerTargets.value.long)
    const shortTarget = Number(scannerTargets.value.short)
    if ((!Number.isInteger(longTarget) || longTarget < 0)
        || (!Number.isInteger(shortTarget) || shortTarget < 0)
        || longTarget + shortTarget < 1) {
      ElMessage.warning('多因子模式请至少设置一个做多或做空目标数量')
      return false
    }
  }
  if (isSinglePair.value && botBaseInfo.value.pair.length !== 1) {
    ElMessage.warning(`${strategyDef.value.label} 只能选择 1 个交易对`)
    return false
  }
  if (isHedgeMode.value) {
    if (botBaseInfo.value.pair.length !== 1) {
      ElMessage.warning('对冲模式仅支持 1 个交易对，请从对冲扫描结果中选择')
      return false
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
  if (!['long', 'short', 'both'].includes(botBaseInfo.value.direction)) {
    ElMessage.warning('请选择方向')
    return false
  }
  if (strategyType.value === 'grid' && !isHedgeMode.value && botBaseInfo.value.direction === 'both') {
    ElMessage.warning('普通网格模式只能选择做多或做空')
    return false
  }

  // ★ 新增：网格资金兜底校验（防止绕过 syncConfig）
  if (strategyType.value === 'grid') {
    // 若动态最低资金尚未计算完成（= 0），说明 GridPanel 还没挂载完成
    if (minGridCapital.value === 0) {
      ElMessage.warning('网格最低资金尚未计算完成，请稍等片刻再保存')
      return false
    }

    // 此时 minGridCapital 已经是【总需求】（单币 * 并发数）了
    if (botBaseInfo.value.capital < minGridCapital.value) {
      ElMessage.warning(
        `资金过低！当前配置${isHedgeMode.value ? '对冲双机器人' : `并发 ${pairSelectMode.value === 'scanner' ? botBaseInfo.value.maxOpenTrades : 1} 个网格`}，` +
        `最低需要 ${minGridCapital.value.toFixed(2)} USDT，否则极易产生无法平仓的尾仓。`
      )
      return false
    }
  }
  // ★ 实盘必须选择有效交易所账户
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

  // ★ capital 必须是有限正数
  const capNum = Number(botBaseInfo.value.capital)
  if (!Number.isFinite(capNum) || capNum <= 0) {
    ElMessage.warning('机器人可用资金必须是大于 0 的数字')
    return false
  }

  // ★ stakeAmount（非网格）必须是有限正数
  if (strategyType.value !== 'grid') {
    const stakeNum = Number(botBaseInfo.value.stakeAmount)
    if (!Number.isFinite(stakeNum) || stakeNum <= 0) {
      ElMessage.warning('单笔保证金必须是大于 0 的数字')
      return false
    }
  }

  // ★ maxOpenTrades 必须是 >=1 的整数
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
      // 对冲模式：分别回写多/空两个机器人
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
    console.warn('[leave] 恢复失败', e)
  }
}

// 对冲模式保存：新建/复制时复用草稿 bot 作为其中一侧并补建对侧，互写 peer_id；
// 编辑时更新本侧 + 对侧（对侧缺失则补建）
const saveHedgeBots = async () => {
  const items = buildHedgePayloads()
  if (!items) {
    ElMessage.error('对冲配置构造失败')
    return false
  }
  const [longItem, shortItem] = items

  const startBot = (id) => {
    if (!id) return
    axios.post(`${API}/bots/${id}/start`).catch((e) => {
      console.warn('[hedge] start 失败', e)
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
        // 对侧机器人缺失（被删除等）：自动补建
        const created = await createBot(peerItem.data)
        peerId = created.id
      }
      // 互写 peer_id 后再各更新一次，保证两侧关联关系落库
      ownItem.data.gridConfig.grid.hedge_peer_id = peerId
      peerItem.data.gridConfig.grid.hedge_peer_id = ownId
      await updateBot(peerId, peerItem.data)
      await updateBot(ownId, ownItem.data)
    }

    strategyConfig.grid.hedge_peer_id = peerId
    startBot(ownId)
    startBot(peerId)
    // 更新 savedPayload 避免互写 peer_id 后被视为有未保存修改
    updateSnapshot()
  } else {
    // 新建：先创建两个机器人，再互写 peer_id 回写配置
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
  saved.value = true
  return true
}

const saveAndRestart = async () => {
  if (!validate()) return false
  if (!hasChanges()) return true

  saving.value = true
  try {
    if (isHedgeMode.value) {
      return await saveHedgeBots()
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
      console.warn('[saveAndRestart] start 失败', e)
      ElMessage.warning({
        message: '后台启动机器人失败，请在列表页手动启动',
        duration: 5000,
      })
    })

    updateSnapshot()
    saved.value = true
    return true
  } catch (e) {
    console.error(e)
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
    saving.value = false
  }
}

/* ══════════════════════════════════════════════════════════════════
 * 12. 加载交易对 / Bot 详情
 * ══════════════════════════════════════════════════════════════════ */
const loadPairs = async () => {
  pairLoading.value = true
  try {
    const { data } = await axios.get(`${API}/exchange/pairs`, {
      params: {
        exchange: 'binance',
        // ★ 核心修改：根据当前选择的模式传 spot 或 futures
        market: botBaseInfo.value.tradingMode === 'spot' ? 'spot' : 'futures'
      },
    })
    // 针对现货和合约的数据结构可能不同，这里做个兼容处理
    pairOptions.value = (data || []).map(item => ({
      name: item.name || item.symbol,
      // 保留其他属性
      ...item
    }))
  } catch (e) {
    console.error('load pairs failed', e)
    ElMessage.error('加载交易对失败')
  } finally {
    pairLoading.value = false
  }
}

/* ══════════════════════════════════════════════════════════════════
 * 13. K 线周期切换
 * ══════════════════════════════════════════════════════════════════ */
const onTimeframeChange = async (newTf) => {
  const oldTf = currentStrategy.value?.timeframe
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

  currentStrategy.value.timeframe = newTf

  ElMessage.warning({
    message: `请点击「下载数据」按钮下载 ${newTf} 数据后再回测`,
    duration: 5000,
    showClose: true,
  })
}

/* ══════════════════════════════════════════════════════════════════
 * 14. 参数实时同步
 * ══════════════════════════════════════════════════════════════════ */
const syncing = ref(false)
const configDirtyDuringBacktest = ref(false)

const syncConfig = async ({ silent = true } = {}) => {
  if (!botId.value || !loaded.value) return false
  if (botBaseInfo.value.capital == null || Number(botBaseInfo.value.capital) <= 0) return false
  if (!isDryRun.value && !botBaseInfo.value.exchangeAccountId) return false

  if (strategyType.value === 'grid') {
    if (minGridCapital.value <= 0) {
      if (!silent) {
        ElMessage.warning('网格最低资金尚未计算完成，请稍等片刻再试')
      }
      return false
    }
    if (Number(botBaseInfo.value.capital) < minGridCapital.value) {
      console.warn(
        `[syncConfig] 资金不足，未提交。capital=${botBaseInfo.value.capital}, min=${minGridCapital.value}`
      )
      return false
    }
  }

  try {
    syncing.value = true

    // 对冲模式：分别回写本侧与对侧机器人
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
    console.error('[syncConfig] failed:', msg, 'payload=', buildPayload())
    return false
  } finally {
    syncing.value = false
  }
}

const syncConfigDebounced = debounce(syncConfig, 600)

watch(
  () => [botBaseInfo.value, botRisk.value, strategyConfig],
  () => {
    if (!loaded.value) return

    if (backtesting.value) {
      configDirtyDuringBacktest.value = true
      logger.log('[backtest] 回测中，配置改动已记录待同步')
      return
    }

    syncConfigDebounced()
  },
  { deep: true }
)

watch(
  () => strategyConfig.entry?.rsi?.value,
  (val) => {
    if (strategyType.value !== 'dca') return   // ★ 新增
    if (!loaded.value) return
    if (val == null) return
    const dir = botBaseInfo.value.direction === 'both'
      ? 'long'
      : botBaseInfo.value.direction
    if (sideFields[dir].entryRsiValue === val) return
    sideFields[dir].entryRsiValue = val
  }
)

watch(
  () => (strategyConfig.dca?.levels || []).map((lv) => ({
    rsi_limit: lv.rsi_limit,
    j_limit: lv.j_limit,
  })),
  (newArr) => {
    if (strategyType.value !== 'dca') return   // ★ 新增
    if (!loaded.value) return
    if (!newArr) return
    const dir = botBaseInfo.value.direction === 'both'
      ? 'long'
      : botBaseInfo.value.direction

    if (sideFields[dir].dcaLevels.length !== newArr.length) {
      sideFields[dir].dcaLevels = newArr.map((x) => ({ ...x }))
      return
    }
    const same = newArr.every((x, i) => {
      const y = sideFields[dir].dcaLevels[i]
      return y && y.rsi_limit === x.rsi_limit && y.j_limit === x.j_limit
    })
    if (same) return
    sideFields[dir].dcaLevels = newArr.map((x) => ({ ...x }))
  },
  { deep: true }
)

watch(
  () => botBaseInfo.value.tradingMode,
  async (mode, oldMode) => {
    if (mode === oldMode) return;

    // 1. 清空当前已选交易对（防止现货选中的拿到合约去跑报错）
    botBaseInfo.value.pair = []

    // 2. 切换杠杆和方向逻辑（保留你原有的）
    if (mode === 'spot') {
      if (botBaseInfo.value.direction === 'short') {
        botBaseInfo.value.direction = 'long'
        ElMessage.info('现货模式不支持做空，已切换为做多')
      }
      botBaseInfo.value.leverage = 1
      botBaseInfo.value.marginMode = 'cross'
    } else {
      if (!botBaseInfo.value.leverage || botBaseInfo.value.leverage < 2) {
        botBaseInfo.value.leverage = 5
      }
    }

    // ★ 核心新增：重新请求对应市场的交易对列表
    await loadPairs()
  }
)

watch(
  () => botBaseInfo.value.direction,
  (dir, oldDir) => {
    const configDir = dir === 'both' ? 'long' : dir
    if (strategyType.value !== 'dca') return   // ★ 新增
    if (!loaded.value) return
    if (dir === oldDir) return

    const newFields = sideFields[configDir]

    if (strategyConfig.entry?.rsi) {           // ★ localConfig → strategyConfig
      strategyConfig.entry.rsi.value = newFields.entryRsiValue
    }

    const curLevels = strategyConfig.dca?.levels || []   // ★ localConfig → strategyConfig
    if (curLevels.length > 0) {
      if (newFields.dcaLevels.length !== curLevels.length) {
        newFields.dcaLevels = curLevels.map(() => ({
          rsi_limit: defaultRsiLimit(dir),
          j_limit: defaultJLimit(dir),
        }))
      }
      curLevels.forEach((lv, i) => {
        const src = newFields.dcaLevels[i] || {}
        lv.rsi_limit = src.rsi_limit ?? defaultRsiLimit(dir)
        lv.j_limit = src.j_limit ?? defaultJLimit(dir)
      })
    }

    strategyConfig.side = configDir            // ★ localConfig → strategyConfig
    logger.log(`[direction] 切换到 ${configDir}，已换入方向相关字段`)
  }
)

watch(pairSelectMode, (mode, oldMode) => {
  const toNames = (arr) => (Array.isArray(arr) ? arr : []).map(p => typeof p === 'string' ? p : p.name)
  const isObjPairs = Array.isArray(botBaseInfo.value.pair)
    && botBaseInfo.value.pair.length > 0
    && typeof botBaseInfo.value.pair[0] === 'object'

  // 离开对象型模式（scanner/hedge）前，把当前交易对缓存回各自的缓存位
  const stashOutgoing = () => {
    if (!isObjPairs) return
    if (oldMode === 'hedge') {
      cachedHedgePairs.value = JSON.parse(JSON.stringify(botBaseInfo.value.pair))
    } else if (oldMode === 'scanner') {
      cachedScannerPairs.value = JSON.parse(JSON.stringify(botBaseInfo.value.pair))
    }
  }

  if (mode === 'manual') {
    stashOutgoing()
    if (oldMode !== 'hedge' && oldMode !== 'scanner') {
      manualPairs.value = toNames(botBaseInfo.value.pair)
    }
    botBaseInfo.value.pair = JSON.parse(JSON.stringify(manualPairs.value))
    botBaseInfo.value.maxOpenTrades = 1
    if (botBaseInfo.value.direction === 'both') botBaseInfo.value.direction = 'long'
  } else if (mode === 'hedge') {
    stashOutgoing()
    if (oldMode === 'manual' || oldMode === undefined) {
      manualPairs.value = toNames(botBaseInfo.value.pair)
    }
    botBaseInfo.value.pair = cachedHedgePairs.value.length > 0
      ? JSON.parse(JSON.stringify(cachedHedgePairs.value))
      : []
    botBaseInfo.value.maxOpenTrades = 1
    botBaseInfo.value.direction = 'both'
    if (botBaseInfo.value.tradingMode === 'spot') {
      botBaseInfo.value.tradingMode = 'futures'
      ElMessage.info('对冲模式需要合约交易（含做空），已切换为合约模式')
    }
  } else if (mode === 'scanner') {
    stashOutgoing()
    if (oldMode === 'manual' || oldMode === undefined || oldMode === 'hedge') {
      if (oldMode !== 'hedge') {
        manualPairs.value = toNames(botBaseInfo.value.pair)
      }
    }
    if (cachedScannerPairs.value.length > 0) {
      botBaseInfo.value.pair = JSON.parse(JSON.stringify(cachedScannerPairs.value))
      // 保留独立设置的最大持仓数；非法时使用通用默认值
      const mot = Number(botBaseInfo.value.maxOpenTrades)
      if (!Number.isInteger(mot) || mot < 1) {
        botBaseInfo.value.maxOpenTrades = Math.max(1, Number(BOT_DEFAULTS.maxOpenTrades) || 1)
      }
      if (strategyType.value === 'grid') {
        if (botBaseInfo.value.direction === 'both') botBaseInfo.value.direction = 'long'
      } else {
        const longs = botBaseInfo.value.pair.filter(p => p.direction === 'LONG').length
        const shorts = botBaseInfo.value.pair.filter(p => p.direction === 'SHORT').length
        if (longs > 0 && shorts > 0) botBaseInfo.value.direction = 'both'
        else if (shorts > 0) botBaseInfo.value.direction = 'short'
        else botBaseInfo.value.direction = 'long'
      }
    } else {
      botBaseInfo.value.pair = []
    }
  }
})

const handleScannerConfirm = (selected, targets = {}, filters = {}) => {
  const newPairs = selected.map(s => ({ name: s.symbol, direction: s.direction }))

  // ★ 持久化多因子目标数量与累积最优开关：grid 存 grid.*，DCA 存 pair_switch.*
  // 方向单选时面板已清零反方向，这里再兜底（确认时方向可能刚被切换）。
  let tLong = Number(targets.long) || 0
  let tShort = Number(targets.short) || 0
  if (botBaseInfo.value.direction === 'long') tShort = 0
  else if (botBaseInfo.value.direction === 'short') tLong = 0
  const tAccumulate = Boolean(targets.accumulate)
  scannerTargets.value = { long: tLong, short: tShort }
  const volumeTopN = Math.min(2000, Math.max(0, Number(filters.volumeTopN ?? scannerFilters.value.volumeTopN)))
  const mcapTopN = Math.min(2000, Math.max(0, Number(filters.mcapTopN ?? scannerFilters.value.mcapTopN)))
  if (strategyType.value === 'grid') {
    if (strategyConfig.grid) {
      strategyConfig.grid.scanner_target_long = tLong
      strategyConfig.grid.scanner_target_short = tShort
      strategyConfig.grid.scanner_volume_top_n = volumeTopN
      strategyConfig.grid.scanner_mcap_top_n = mcapTopN
      strategyConfig.grid.scanner_accumulate = tAccumulate
    }
  } else {
    if (!strategyConfig.pair_switch || typeof strategyConfig.pair_switch !== 'object') {
      strategyConfig.pair_switch = { mode: 'manual', dynamic_whitelist: false }
    }
    strategyConfig.pair_switch.scanner_target_long = tLong
    strategyConfig.pair_switch.scanner_target_short = tShort
    strategyConfig.pair_switch.scanner_volume_top_n = volumeTopN
    strategyConfig.pair_switch.scanner_mcap_top_n = mcapTopN
    strategyConfig.pair_switch.scanner_accumulate = tAccumulate
  }
  if (pairSelectMode.value !== 'scanner') {
    if (Array.isArray(botBaseInfo.value.pair)) {
      manualPairs.value = botBaseInfo.value.pair.map(p => typeof p === 'string' ? p : p.name)
    }
    pairSelectMode.value = 'scanner'
  }
  botBaseInfo.value.pair = newPairs
  cachedScannerPairs.value = JSON.parse(JSON.stringify(newPairs))

  // 最大持仓数与本次筛选出的交易对数量相互独立
  const mot = Number(botBaseInfo.value.maxOpenTrades)
  if (!Number.isInteger(mot) || mot < 1) {
    botBaseInfo.value.maxOpenTrades = Math.max(1, Number(BOT_DEFAULTS.maxOpenTrades) || 1)
  }

  if (strategyType.value !== 'grid') {
    if (tLong > 0 && tShort > 0) botBaseInfo.value.direction = 'both'
    else if (tShort > 0) botBaseInfo.value.direction = 'short'
    else botBaseInfo.value.direction = 'long'
  } else if (botBaseInfo.value.direction === 'both') {
    botBaseInfo.value.direction = 'long'
  }

  scannerVisible.value = false
}

const handleHedgeConfirm = (rows, filters = {}) => {
  const row = Array.isArray(rows) ? rows[0] : rows
  if (!row) return
  const symbol = row.symbol || row.name
  if (!symbol) return

  const newPairs = [{ name: symbol, direction: 'HEDGE' }]
  cachedHedgePairs.value = JSON.parse(JSON.stringify(newPairs))
  if (strategyConfig.grid) {
    strategyConfig.grid.scanner_volume_top_n = Math.min(
      2000, Math.max(0, Number(filters.volumeTopN ?? scannerFilters.value.volumeTopN))
    )
    strategyConfig.grid.scanner_mcap_top_n = Math.min(
      2000, Math.max(0, Number(filters.mcapTopN ?? scannerFilters.value.mcapTopN))
    )
  }

  if (pairSelectMode.value !== 'hedge') {
    if (Array.isArray(botBaseInfo.value.pair)) {
      manualPairs.value = botBaseInfo.value.pair.map(p => typeof p === 'string' ? p : p.name)
    }
    pairSelectMode.value = 'hedge'
  }
  botBaseInfo.value.pair = newPairs
  botBaseInfo.value.maxOpenTrades = 1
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
/* ══════════════════════════════════════════════════════════════════
 * 15. 回测
 * ══════════════════════════════════════════════════════════════════ */
const backtesting = ref(false)
const backtestResult = ref(null)
const backtestJobId = ref(null)
const backtestStage = ref('')
const backtestPercent = ref(0)
const backtestElapsed = ref(0)
const backtestError = ref('')
const backtestErrorStage = ref('')
const downloadingReport = ref(false)
const downloadingLogs = ref(false)
// 下载或回测任一运行中，用于隐藏下载相关的预检/日志等区块，避免布局拥挤
const isAnyRunning = computed(() => downloading.value || backtesting.value)
const downloadExcludedPairs = ref([])
const downloadExcludedSummary = computed(() => {
  const shown = downloadExcludedPairs.value.slice(0, 12)
  const details = shown.map(item => `${item.pair}（${item.reason}）`).join('、')
  const remaining = downloadExcludedPairs.value.length - shown.length
  return remaining > 0 ? `${details}，另有 ${remaining} 个` : details
})
const backtestExcludedPairs = ref([])
const backtestExcludedSummary = computed(() => {
  const shown = backtestExcludedPairs.value.slice(0, 12)
  const details = shown.map(item => `${item.pair}（${item.reason}）`).join('、')
  const remaining = backtestExcludedPairs.value.length - shown.length
  const capped = backtestExcludedPairs.value.some(
    item => typeof item.reason === 'string' && item.reason.includes('内存保护')
  )
  const prefix = capped
    ? '已达到单次回测内存保护上限，优先保留历史入选次数最多的交易对。'
    : ''
  return `${prefix}${details}${remaining > 0 ? `，另有 ${remaining} 个` : ''}`
})
let pollTimer = null
let elapsedTimer = null
let backtestPollToken = 0
let backtestPollAbort = null
const BACKTEST_POLL_INTERVAL = 1200
const BACKTEST_POLL_MAX_INTERVAL = 8000

const clearBacktestTimers = () => {
  backtestPollToken += 1
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
  if (elapsedTimer) {
    clearInterval(elapsedTimer)
    elapsedTimer = null
  }
  if (backtestPollAbort) {
    backtestPollAbort.abort()
    backtestPollAbort = null
  }
}

const equityCurve = computed(() => {
  // 优先使用后端返回的浮动权益曲线（含未实现盈亏，按时间轴）
  const mtm = backtestResult.value?.equity_curve
  if (Array.isArray(mtm) && mtm.length >= 2) {
    const maxPoints = 600
    const step = Math.max(1, Math.ceil(mtm.length / maxPoints))
    const pts = []
    for (let i = 0; i < mtm.length; i += step) {
      const p = mtm[i]
      if (p && Number.isFinite(p.time) && Number.isFinite(p.balance)) {
        pts.push({ x: p.time, y: p.balance })
      }
    }
    const last = mtm[mtm.length - 1]
    if (last && Number.isFinite(last.time) && Number.isFinite(last.balance)
        && pts.length && pts[pts.length - 1].x !== last.time) {
      pts.push({ x: last.time, y: last.balance })
    }
    if (pts.length >= 2) return pts
  }
  // 兜底：按已平仓交易累计（仅实亏口径）
  const trades = backtestResult.value?.trades || []
  if (!trades.length) return []
  let balance = backtestResult.value?.summary?.starting_balance || 100
  const points = [{ x: 0, y: balance }]
  trades.forEach((t, i) => {
    balance += t.profit_abs || 0
    points.push({ x: i + 1, y: balance })
  })
  return points
})

const chartWidth = 400
const chartHeight = 160

const equityCurvePoints = computed(() => {
  const pts = equityCurve.value
  if (pts.length < 2) return ''
  const xs = pts.map((p) => p.x)
  const ys = pts.map((p) => p.y)
  const minX = Math.min(...xs)
  const maxX = Math.max(...xs)
  const minY = Math.min(...ys)
  const maxY = Math.max(...ys)
  const padX = 10
  const padY = 10
  return pts
    .map((p) => {
      const x = padX + ((p.x - minX) / (maxX - minX || 1)) * (chartWidth - padX * 2)
      const y = chartHeight - padY - ((p.y - minY) / (maxY - minY || 1)) * (chartHeight - padY * 2)
      return `${x.toFixed(1)},${y.toFixed(1)}`
    })
    .join(' ')
})

// 对冲双腿回测：腿级摘要取值（优先顶层字段，回退 leg.summary）
const hedgeLegTrades = (leg) => leg?.total_trades ?? leg?.summary?.total_trades ?? '-'
const hedgeLegProfit = (leg) => leg?.absolute_profit ?? leg?.summary?.absolute_profit
const hedgeLegProfitText = (leg) => {
  const v = hedgeLegProfit(leg)
  return typeof v === 'number' ? v.toFixed(2) : '-'
}

const normalizeBacktestResult = (result) => {
  if (
    !result
    || typeof result !== 'object'
    || !result.summary
    || typeof result.summary !== 'object'
  ) {
    return null
  }
  return {
    ...result,
    summary: { ...result.summary },
    pairs: Array.isArray(result.pairs) ? result.pairs : [],
    exit_reasons: Array.isArray(result.exit_reasons) ? result.exit_reasons : [],
    trades: Array.isArray(result.trades) ? result.trades : [],
  }
}

const startPolling = (id, jobId) => {
  clearBacktestTimers()
  const token = backtestPollToken
  let delay = BACKTEST_POLL_INTERVAL
  let pollFailures = 0

  elapsedTimer = setInterval(() => {
    backtestElapsed.value += 0.8
  }, 800)

  const poll = async () => {
    if (token !== backtestPollToken) return
    const controller = new AbortController()
    backtestPollAbort = controller
    try {
      const res = await getBacktestProgress(id, jobId, { signal: controller.signal })
      if (token !== backtestPollToken) return
      const data = res?.data || res
      delay = BACKTEST_POLL_INTERVAL
      pollFailures = 0

      backtestStage.value = data.stage || ''
      backtestPercent.value = data.percent || 0
      if (typeof data.elapsed === 'number') {
        backtestElapsed.value = data.elapsed
      }
      const backtestFinished = ['success', 'failed', 'cancelled'].includes(data.status)
      if (backtestLogsVisible.value || backtestFinished) {
        if (backtestFinished && !backtestLogText.value) {
          backtestLogCursor.value = 0
        }
        try {
          await fetchJobLogs(id, jobId, 'backtest')
        } catch (e) {
          console.error('[backtest log polling] failed', e)
        }
      }

      if (backtestFinished) {
        clearBacktestTimers()
        backtesting.value = false
        clearJobId('backtest', id)

        if (configDirtyDuringBacktest.value) {
          configDirtyDuringBacktest.value = false
          try {
            await syncConfig()
            logger.log('[backtest] 回测结束，已补同步 config')
          } catch (e) {
            console.warn('[backtest] 回测结束补同步失败', e)
          }
        }

        if (data.status === 'success') {
          const normalized = normalizeBacktestResult(data.result)
          if (!normalized) {
            backtestErrorStage.value = data.stage || '解析结果失败'
            backtestError.value = (
              '回测已结束，但后端没有返回有效的回测结果（summary/trades 缺失）。'
              + '请展开回测日志确认 freqtrade 是否正常产出报告。'
            )
            ElMessage.error('回测已完成，但结果为空或格式异常')
            return
          }
          backtestError.value = ''
          backtestErrorStage.value = ''
          backtestResult.value = normalized
          ElMessage.success(`回测完成，耗时 ${formatElapsed(data.elapsed)}`)
        } else if (data.status === 'cancelled') {
          backtestError.value = ''
          backtestErrorStage.value = ''
          ElMessage.info('回测已取消')
        } else {
          const err = data.error || '回测失败，freqtrade 未返回详细错误'
          backtestErrorStage.value = data.stage || '回测失败'
          backtestError.value = err
          if (
            err.includes('No data') ||
            err.includes('no data') ||
            err.includes('missing') ||
            err.includes('not found')
          ) {
            ElMessage.warning({
              message: '该时间区间数据缺失，请先点「下载数据」',
              duration: 5000,
            })
          } else {
            ElMessage.error(err)
          }
        }
        return
      }
    } catch (e) {
      if (token !== backtestPollToken || axios.isCancel(e)) return
      console.error('[backtest polling] failed', e)
      pollFailures += 1

      if (e?.response?.status === 404) {
        clearBacktestTimers()
        backtesting.value = false
        clearJobId('backtest', id)
        backtestJobId.value = null
        backtestErrorStage.value = '查询回测进度失败'
        backtestError.value = (
          '回测任务不存在或已丢失（后端可能已重启）。请重新发起回测。'
        )
        return
      }

      if (pollFailures >= 5) {
        clearBacktestTimers()
        backtesting.value = false
        backtestErrorStage.value = '查询回测进度失败'
        backtestError.value = (
          `连续 ${pollFailures} 次无法获取回测进度：`
          + `${e?.message || e}。请检查后端服务与网络后重试。`
        )
        ElMessage.error('无法获取回测进度，请查看页面提示')
        return
      }

      delay = Math.min(Math.round(delay * 1.5), BACKTEST_POLL_MAX_INTERVAL)
    } finally {
      if (backtestPollAbort === controller) backtestPollAbort = null
    }

    if (token !== backtestPollToken) return
    pollTimer = setTimeout(poll, delay)
  }

  pollTimer = setTimeout(poll, 0)
}

const enabledBotRiskLabels = () => {
  const risk = botRisk.value || {}
  const labels = []
  if (risk.tp_enabled) labels.push('止盈')
  if (risk.sl_enabled) labels.push('止损')
  if (risk.trail_enabled) labels.push('追踪止损')
  if (
    (risk.tp_enabled && risk.auto_stop_on_tp)
    || (risk.sl_enabled && risk.auto_stop_on_sl)
    || (risk.trail_enabled && risk.auto_stop_on_trail)
  ) {
    labels.push('自动停止')
  }
  return labels
}

const isBotInComboGroup = async () => {
  const id = Number(botId.value)
  if (!id) return false
  const ids = [id]
  const peerId = Number(strategyConfig.grid?.hedge_peer_id) || null
  if (isHedgeMode.value && peerId) ids.push(peerId)
  try {
    const { data } = await axios.get(`${API}/combo`)
    const groups = Array.isArray(data?.groups) ? data.groups : []
    return groups.some(group => {
      if (group?.enabled === false || !(Number(group?.target_profit) > 0)) return false
      const groupIds = (group?.bot_ids || []).map(Number)
      return ids.every(item => groupIds.includes(item))
    })
  } catch (e) {
    console.warn('[backtest] 读取联合止盈分组失败，跳过该提示', e)
    return false
  }
}

const warnBacktestRiskUnsupported = async () => {
  const labels = enabledBotRiskLabels()
  const inCombo = await isBotInComboGroup()
  const peerId = Number(strategyConfig.grid?.hedge_peer_id) || null
  const hedgeComboSimulated = inCombo && isHedgeMode.value && !isDraft.value && !!peerId
  const comboUnsupported = inCombo && !hedgeComboSimulated

  if (!labels.length && !comboUnsupported) return

  const unsupported = []
  if (labels.length) unsupported.push(`bot 级${labels.join('、')}`)
  if (comboUnsupported) unsupported.push('跨 bot 联合止盈')
  const note = hedgeComboSimulated
    ? '对冲模式下该联合止盈会由 HedgeGridBacktest 按策略内仿真回放；换币是否执行取决于两腿的「联合止盈换币」开关。'
    : ''

  try {
    await ElMessageBox.alert(
      `回测暂不支持 ${unsupported.join('、')}，本次结果仅包含策略自身的网格止盈/止损逻辑。` +
      `${note}点击「继续回测」仍会正常执行回测。`,
      '回测提示',
      {
        type: 'warning',
        confirmButtonText: '继续回测',
        showClose: true,
      }
    )
  } catch {
    // 用户直接关闭弹窗时也继续发起回测
  }
}

const handleBacktest = async () => {
  if (backtesting.value) return

  if (botBaseInfo.value.tradingMode === 'spot') {
    ElMessage.warning('暂不支持 spot 回测，请切换为合约模式后再试')
    return
  }
  // scanner 模式回测由历史扫描器在全市场候选池内选币，不要求预选交易对
  if (!botBaseInfo.value.pair?.length && pairSelectMode.value !== 'scanner') {
    ElMessage.warning('请先选择交易对')
    return
  }
  if (!currentStrategy.value.timeframe) {
    ElMessage.warning('请先选择 K 线周期')
    return
  }
  if (!botId.value) {
    ElMessage.warning('请先保存机器人')
    return
  }

  if (!backtestRange.value || backtestRange.value.length !== 2) {
    backtestRange.value = defaultRange()
  }

  const synced = await syncConfig({ silent: false })
  if (!synced) {
    ElMessage.warning('配置尚未同步成功，请检查资金与参数后再试')
    return
  }

  await warnBacktestRiskUnsupported()

  const [startStr, endStr] = backtestRange.value
  const timerange = `${startStr}-${endStr}`
  const side = strategyType.value === 'grid'
    ? (currentStrategy.value.grid?.hedge_side || (botBaseInfo.value.direction === 'short' ? 'short' : 'long'))
    : botBaseInfo.value.direction

  saveRange(botId.value, backtestRange.value)

  backtesting.value = true
  backtestResult.value = null
  backtestError.value = ''
  backtestErrorStage.value = ''
  backtestExcludedPairs.value = []
  backtestStage.value = '提交任务'
  backtestPercent.value = 0
  backtestElapsed.value = 0
  backtestLogsVisible.value = false
  backtestLogText.value = ''
  backtestLogCursor.value = 0

  try {
    const hedgePayloads = isHedgeMode.value ? buildHedgePayloads() : null
    const hedgePeerId = Number(strategyConfig.grid?.hedge_peer_id) || null
    const useTempHedge = !!hedgePayloads && (isDraft.value || !hedgePeerId)
    const payload = {
      side,
      timeframe: currentStrategy.value.timeframe || (strategyType.value === 'grid' ? '5m' : '30m'),
      timerange,
      auto_download: false,
    }
    if (useTempHedge) {
      payload.hedge_legs = hedgePayloads.map(item => ({
        side: item.side,
        data: item.data,
      }))
    }
    const res = await startBacktest(botId.value, payload)
    const data = res?.data || res
    if (!data?.job_id) {
      throw new Error('后端未返回 job_id，回测任务未启动')
    }
    backtestJobId.value = data.job_id
    saveJobId('backtest', botId.value, data.job_id)
    backtestExcludedPairs.value = data.excluded_pairs || []
    if (data.hedge) {
      const hedge = data.hedge
      const tempLabel = hedge.temporary ? '（草稿临时配置，不创建机器人）' : ''
      let message = `对冲回测已启动：共享钱包双腿固定单币${tempLabel}`
      if (hedge.switch_enabled) {
        message = `对冲回测已启动：共享钱包双腿 + 联合止盈平仓 + 换币仿真${tempLabel}`
      } else if (hedge.combo_close_enabled) {
        message = `对冲回测已启动：共享钱包双腿 + 联合止盈平仓（不换币）${tempLabel}`
      }
      ElMessage.info({ message, duration: 6000 })
    }
    startPolling(botId.value, data.job_id)
  } catch (e) {
    backtesting.value = false
    clearBacktestTimers()
    console.error(e)
    const detail = e?.response?.data?.detail || e?.message || '回测启动失败'
    backtestErrorStage.value = '启动回测失败'
    backtestError.value = typeof detail === 'string' ? detail : JSON.stringify(detail)
    ElMessage.error(backtestError.value)
  }
}

const handleCancelBacktest = async () => {
  if (!backtestJobId.value || !botId.value) return
  try {
    await cancelBacktest(botId.value, backtestJobId.value)
    ElMessage.info('已请求取消回测')
  } catch (e) {
    console.error(e)
  }
}

const handleDownloadBacktestReport = async () => {
  if (downloadingReport.value) return
  if (!botId.value || !backtestJobId.value || !backtestResult.value) return

  downloadingReport.value = true
  try {
    const res = await downloadBacktestReport(botId.value, backtestJobId.value)
    const blob = res?.data
    if (!(blob instanceof Blob)) {
      throw new Error('回测报告响应不是文件')
    }

    const disposition = res?.headers?.['content-disposition'] || ''
    const match = disposition.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i)
    const filename = match?.[1]
      ? decodeURIComponent(match[1])
      : `backtest_report_bot${botId.value}_${backtestJobId.value}.txt`

    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 0)
    ElMessage.success('回测报告已下载')
  } catch (e) {
    console.error(e)
    let message = '回测报告下载失败'
    const data = e?.response?.data
    if (data instanceof Blob) {
      try {
        const text = await data.text()
        const parsed = JSON.parse(text)
        message = parsed?.detail || message
      } catch {
        // 保留默认错误提示
      }
    } else if (data?.detail) {
      message = data.detail
    }
    ElMessage.error(message)
  } finally {
    downloadingReport.value = false
  }
}

const handleDownloadBacktestLogs = async () => {
  if (downloadingLogs.value) return
  if (!botId.value || !backtestJobId.value) return

  downloadingLogs.value = true
  try {
    const res = await downloadBacktestLogs(botId.value, backtestJobId.value)
    const blob = res?.data
    if (!(blob instanceof Blob)) {
      throw new Error('回测日志响应不是文件')
    }

    const disposition = res?.headers?.['content-disposition'] || ''
    const match = disposition.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i)
    const filename = match?.[1]
      ? decodeURIComponent(match[1])
      : `backtest_logs_bot${botId.value}_${backtestJobId.value}.txt`

    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 0)
    ElMessage.success('回测日志已下载')
  } catch (e) {
    console.error(e)
    let message = '回测日志下载失败'
    const data = e?.response?.data
    if (data instanceof Blob) {
      try {
        const text = await data.text()
        const parsed = JSON.parse(text)
        message = parsed?.detail || message
      } catch {
        // 保留默认错误提示
      }
    } else if (data?.detail) {
      message = data.detail
    }
    ElMessage.error(message)
  } finally {
    downloadingLogs.value = false
  }
}

/* ══════════════════════════════════════════════════════════════════
 * 16. 下载数据 / 保存策略 / 保存并启动 / 返回
 * ══════════════════════════════════════════════════════════════════ */
const handleDownloadData = async () => {
  if (downloading.value) return

  if (botBaseInfo.value.tradingMode === 'spot') {
    ElMessage.warning('暂不支持 spot 回测，请切换为合约模式后再试')
    return
  }
  // scanner 模式下载同样由历史扫描器在全市场候选池内选币，不要求预选交易对
  if (!botBaseInfo.value.pair?.length && pairSelectMode.value !== 'scanner') {
    ElMessage.warning('请先选择交易对')
    return
  }
  if (!currentStrategy.value.timeframe) {
    ElMessage.warning('请先选择 K 线周期')
    return
  }
  if (!backtestRange.value || backtestRange.value.length !== 2) {
    backtestRange.value = defaultRange()
  }
  if (!botId.value) {
    ElMessage.warning('请先保存机器人')
    return
  }

  const synced = await syncConfig({ silent: false })
  if (!synced) {
    ElMessage.warning('配置尚未同步成功，请检查资金与参数后再试')
    return
  }

  const [startStr, endStr] = backtestRange.value
  const timerange = `${startStr}-${endStr}`
  const side = strategyType.value === 'grid'
    ? (currentStrategy.value.grid?.hedge_side || (botBaseInfo.value.direction === 'short' ? 'short' : 'long'))
    : botBaseInfo.value.direction

  saveRange(botId.value, backtestRange.value)

  downloading.value = true
  downloadPercent.value = 0
  downloadElapsed.value = 0
  downloadStage.value = '提交任务'
  downloadProgressCurrent.value = 0
  downloadProgressTotal.value = 0
  downloadLogsVisible.value = false
  downloadLogText.value = ''
  downloadLogCursor.value = 0
  downloadExcludedPairs.value = []

  try {
    const res = await startDownload(botId.value, {
      side,
      timeframe: currentStrategy.value.timeframe || (strategyType.value === 'grid' ? '5m' : '30m'),
      timerange,
    })
    const data = res?.data || res
    downloadExcludedPairs.value = data.excluded_pairs || []

    if (data.skipped) {
      downloading.value = false
      downloadPercent.value = 100
      ElMessage.success('数据已下载')
      return
    }

    downloadJobId.value = data.job_id
    saveJobId('download', botId.value, data.job_id)
    startDownloadPolling(botId.value, data.job_id)
  } catch (e) {
    downloading.value = false
    clearDownloadTimers()
    console.error(e)
    ElMessage.error(e?.response?.data?.detail || '下载启动失败')
  }
}

const handleCancelDownload = async () => {
  if (!downloadJobId.value || !botId.value) return
  try {
    await cancelDownload(botId.value, downloadJobId.value)
    ElMessage.info('已请求取消下载')
  } catch (e) {
    console.error(e)
  }
}

const handleSaveStrategy = () => {
  ElMessage.success('策略已更新')
}

const handleSaveAndStart = async () => {
  if (!validate()) return

  if (isCopy.value) {
    saving.value = true
    try {
      if (isHedgeMode.value) {
        const ok = await saveHedgeBots()
        if (!ok) return
      } else {
        const payload = buildPayload()
        await updateBot(botId.value, payload)
        isDraft.value = false
        axios.post(`${API}/bots/${botId.value}/start`).catch((e) => {
          console.warn('[copy] start 失败', e)
        })
      }
      ElMessage.success('复制成功')
      router.push({ name: 'BotList' })
    } catch (e) {
      console.error(e)
      ElMessage.error(e?.response?.data?.detail || e?.message || '复制失败')
    } finally {
      saving.value = false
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

  if (backtesting.value) {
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

  const success = await saveAndRestart()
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
    console.warn('[leave] 清理草稿失败', e)
  }
}

const skipLeaveGuard = ref(false)

const goBack = async () => {
  skipLeaveGuard.value = true
  try {
    await router.push({ name: 'BotList' })
  } catch (e) {
    skipLeaveGuard.value = false
    console.warn('[goBack] 返回机器人列表失败', e)
  }
}

/* ══════════════════════════════════════════════════════════════════
 * 17. 路由离开守卫
 * ══════════════════════════════════════════════════════════════════ */
onBeforeRouteLeave(async (to, from) => {
  if (skipLeaveGuard.value) {
    skipLeaveGuard.value = false
    await discardDraftIfNeeded()
    return true
  }

  if (downloading.value) {
    try {
      await ElMessageBox.confirm(
        '数据下载正在进行中，离开会丢失进度。确定离开吗？',
        '提示',
        { type: 'warning' }
      )
    } catch {
      return false
    }

    if (downloadJobId.value && botId.value) {
      try { await cancelDownload(botId.value, downloadJobId.value) } catch {}
    }
    clearDownloadTimers()
    downloading.value = false
  }

  if (backtesting.value) {
    try {
      await ElMessageBox.confirm(
        '回测正在进行中，离开会丢失进度。确定离开吗？',
        '提示',
        { type: 'warning' }
      )
    } catch {
      return false
    }

    if (configDirtyDuringBacktest.value) {
      configDirtyDuringBacktest.value = false
      try { await syncConfig() } catch {}
    }
    if (backtestJobId.value && botId.value) {
      try { await cancelBacktest(botId.value, backtestJobId.value) } catch {}
    }
    clearBacktestTimers()
    backtesting.value = false
  }

  if (!isEdit.value) {
    await discardDraftIfNeeded()
    return true
  }
  if (!hasChanges()) {
    await discardDraftIfNeeded()
    return true
  }

  let action = 'confirm'
  try {
    await ElMessageBox.confirm(
      '当前配置有未保存的修改，直接离开将不会生效。\n\n是否保存配置并重启机器人？',
      '有未保存的修改',
      {
        type: 'warning',
        confirmButtonText: '保存并退出',
        cancelButtonText: '直接退出',
        distinguishCancelAndClose: true,
        closeOnClickModal: false,
        closeOnPressEscape: true,
        showClose: true,
      }
    )
  } catch (e) {
    action = typeof e === 'string' ? e : 'close'
  }

  if (action === 'cancel') {
    try { await revertToSnapshot() } catch (e) {
      console.warn('[leave] revert failed', e)
    }
    await discardDraftIfNeeded()
    return true
  }

  if (action === 'close') {
    return false
  }

  const success = await saveAndRestart()
  if (!success) return false

  await discardDraftIfNeeded()
  return true
})

/* ══════════════════════════════════════════════════════════════════
 * 18. 生命周期
 * ══════════════════════════════════════════════════════════════════ */
// 切换 bot 时：停止旧 bot 的轮询并清理状态，然后恢复新 bot 的运行中任务
watch(botId, (newId, oldId) => {
  if (newId === oldId) return
  clearDownloadTimers()
  clearBacktestTimers()
  downloading.value = false
  backtesting.value = false
  downloadJobId.value = null
  backtestJobId.value = null
  downloadStage.value = ''
  downloadPercent.value = 0
  downloadProgressCurrent.value = 0
  downloadProgressTotal.value = 0
  downloadLogText.value = ''
  downloadLogCursor.value = 0
  downloadLogsVisible.value = false
  backtestStage.value = ''
  backtestPercent.value = 0
  backtestLogText.value = ''
  backtestLogCursor.value = 0
  backtestLogsVisible.value = false
  backtestError.value = ''
  backtestErrorStage.value = ''
  if (newId) restoreActiveJobs()
})

onMounted(async () => {
  reloadExchangeAccounts()
  try { await fetchBots({ force: true }) } catch (e) { /* 占用信息仅用于灰化，后端仍兜底校验 */ }
  if (!isEdit.value && !isCopy.value) {
    const account = exchangeAccounts.value.find(item => item.isDefault)
      || exchangeAccounts.value[0]
    if (account) {
      botBaseInfo.value.exchangeAccountId = account.id
    }
  }
  await loadPairs()
  await loadBotDetail() // 这里面会赋值 capital

  await loadLiveBalance() // 这里会判断：如果是编辑已保存的，会直接 return，不覆盖

  loaded.value = true
  inferPresetFromRange()

  // ★ 核心修复 3：等一切准备就绪了，再打开 watch 的触发开关
  isInitialLoaded.value = true

  // 页面加载完成后恢复运行中的下载/回测任务（刷新页面不丢失）
  restoreActiveJobs()
})

onUnmounted(() => {
  clearBacktestTimers()
  clearDownloadTimers()
})
</script>

<style scoped>
/* ══════════════════════════════════════════════════════════════════
 * 页面骨架
 * ══════════════════════════════════════════════════════════════════ */
.bot-config-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.config-header {
  display: flex;
  align-items: center;
  gap: 16px;
}

.config-title {
  margin: 0;
  font-size: 22px;
  font-weight: 600;
  color: var(--text-main);
  flex: 1;
}

.config-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}

.config-left {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.config-right {
  min-width: 0;
  position: sticky;
  top: 16px;
}

/* ══════════════════════════════════════════════════════════════════
 * 卡片通用
 * ══════════════════════════════════════════════════════════════════ */
.unified-card,
.strategy-card,
.backtest-card {
  border-radius: 12px;
}

.unified-card :deep(.el-card__header),
.strategy-card :deep(.el-card__header),
.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

.unified-card :deep(.el-card__body) {
  padding: 0;
}

.strategy-card :deep(.el-card__body) {
  padding: 12px;
}

.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
}

.card-head__title {
  font-size: 16px;
  font-weight: 600;
  color: var(--text-main);
}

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

.form-item-hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.4;
  margin-top: 4px;
}

/* ══════════════════════════════════════════════════════════════════
 * 基础配置卡片：Element Plus 组件字号放大
 * ══════════════════════════════════════════════════════════════════ */
.unified-card :deep(.el-input__inner),
.unified-card :deep(.el-select__placeholder),
.unified-card :deep(.el-radio-button__inner),
.unified-card :deep(.el-input-number__decrease),
.unified-card :deep(.el-input-number__increase),
.unified-card :deep(.el-text) {
  font-size: 14px;
}

.unified-card :deep(.el-radio-button__inner) {
  font-size: 14px !important;
}

.unified-card :deep(.el-input-number .el-input__inner) {
  font-size: 14px;
}

.unified-card :deep(.el-input__wrapper),
.unified-card :deep(.el-select__wrapper),
.unified-card :deep(.el-input-number .el-input__wrapper) {
  min-height: 34px;
}

.unified-card :deep(.el-input-number .el-input__inner) {
  height: 34px;
  line-height: 34px;
}

/* ══════════════════════════════════════════════════════════════════
 * 策略配置卡片
 * ══════════════════════════════════════════════════════════════════ */
.strategy-card .card-head__title {
  font-size: 16px;
}

.strategy-card :deep(.compact-form .el-form-item__label) {
  font-size: 14px;
  line-height: 32px;
}

.strategy-card :deep(.compact-form .el-input__inner),
.strategy-card :deep(.compact-form .el-select__placeholder) {
  font-size: 14px;
}

/* ══════════════════════════════════════════════════════════════════
 * 回测卡片
 * ══════════════════════════════════════════════════════════════════ */
.backtest-card .bt-header__title {
  font-size: 16px;
}

.backtest-card :deep(.el-radio-button__inner) {
  font-size: 14px !important;
  padding: 6px 12px;
}

.backtest-card :deep(.bt-date-single .el-input__inner) {
  font-size: 13px;
}
.backtest-card .bt-range-sep {
  font-size: 13px;
}
.backtest-card .bt-range-display,
.backtest-card .bt-range-display__label,
.backtest-card .bt-range-display__value {
  font-size: 13px;
}

.backtest-card .bt-metric__label {
  font-size: 14px;
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.backtest-card .bt-metric__value {
  font-size: 18px;
}

.bt-metric__info {
  color: var(--el-text-color-placeholder);
  cursor: help;
  font-size: 13px;
}

.backtest-card .bt-section__title {
  font-size: 14px;
}

.backtest-card :deep(.el-table) {
  font-size: 13px;
}
.backtest-card :deep(.el-table th.el-table__cell) {
  font-size: 13px;
}

.backtest-card .bt-progress__pct,
.backtest-card .bt-progress__row,
.backtest-card .bt-progress__tip,
.backtest-card .bt-progress__stage,
.backtest-card .bt-progress__elapsed {
  font-size: 14px;
}

.backtest-card :deep(.el-empty__description p) {
  font-size: 14px;
}

.backtest-card {
  min-height: calc(100vh - 200px);
  display: flex;
  flex-direction: column;
}
/* 内容自上而下排列，避免整体居中导致各区块挤在一起 */
.backtest-card :deep(.el-card__body) {
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: flex-start;
  gap: 12px;
  overflow: auto;
}
/* 仅空状态时居中展示 */
.backtest-card:not(.is-running) :deep(.el-card__body) > .el-empty {
  flex: 1;
  align-self: stretch;
  display: flex;
  justify-content: center;
}

.bt-header {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 4px;
  width: 100%;
  padding: 0;
}

.bt-header__title {
  font-size: 16px;
  font-weight: 600;
  color: var(--text-main);
  align-self: flex-start;
  line-height: 1.2;
  margin: 0;
}

.bt-date-picker {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  width: 100%;
}

.bt-date-picker :deep(.el-radio-group) {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 4px;
}

.bt-date-row {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  width: 100%;
}

.bt-date-single {
  width: 152px;
  flex: none;
}

.bt-date-single :deep(.el-input__wrapper) {
  padding: 0 8px;
  height: 30px;
}

.bt-date-single :deep(.el-input__inner) {
  font-size: 13px;
  color: var(--el-text-color-primary);
}

.bt-range-sep {
  flex: none;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.bt-range-display {
  font-size: 13px;
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
  display: flex;
  gap: 4px;
  align-items: center;
}

.bt-range-display__label {
  color: var(--el-text-color-placeholder);
}

.bt-range-display__value {
  color: var(--el-text-color-primary);
  font-weight: 500;
}

/* ══════════════════════════════════════════════════════════════════
 * 回测进度视图
 * ══════════════════════════════════════════════════════════════════ */
.bt-progress {
  width: 100%;
  padding: 32px 24px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.bt-progress__pct {
  font-size: 14px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}
.bt-progress__row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 14px;
  color: var(--el-text-color-regular);
}
.bt-progress__stage {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.bt-progress__elapsed {
  font-variant-numeric: tabular-nums;
  color: var(--el-text-color-secondary);
}
.bt-progress__count {
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
}
.bt-progress__tip {
  font-size: 14px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-light);
  padding: 6px 10px;
  border-radius: 6px;
  line-height: 1.5;
}
.bt-progress__actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.bt-log-view {
  max-height: 260px;
  margin: 0;
  overflow: auto;
  padding: 10px 12px;
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
  background: var(--el-fill-color-lighter);
  color: var(--el-text-color-primary);
  font: 12px/1.5 Consolas, Monaco, monospace;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.bt-failure-alert {
  margin-bottom: 4px;
}
.bt-failure__stage {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 6px;
}
.bt-failure__text {
  max-height: 180px;
  margin: 0 0 6px;
  overflow: auto;
  padding: 8px 10px;
  border-radius: 4px;
  background: var(--el-fill-color-lighter);
  color: var(--el-text-color-primary);
  font: 12px/1.5 Consolas, Monaco, monospace;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

/* ══════════════════════════════════════════════════════════════════
 * 回测结果
 * ══════════════════════════════════════════════════════════════════ */
.backtest-result {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 4px;
}

.bt-result-actions {
  position: sticky;
  top: 0;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 10px 12px;
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.04);
}
.bt-result-actions__info {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  min-width: 0;
}
.bt-result-actions__title {
  font-size: 15px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}
.bt-result-actions__range {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-light);
  padding: 3px 8px;
  border-radius: 4px;
  font-variant-numeric: tabular-nums;
}
.bt-report-button {
  flex-shrink: 0;
}
.bt-result-footer {
  display: flex;
  justify-content: flex-end;
  padding-top: 4px;
  border-top: 1px dashed var(--el-border-color-lighter);
}
.bt-result-footer .el-button {
  margin-top: 8px;
}

.bt-range-header {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-light);
  padding: 8px 12px;
  border-radius: 6px;
}

/* 原先的网格是 3 列，现在增加了两个指标（11个），改为 4 列更紧凑好看 */
.bt-summary {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

/* 针对小屏幕响应式调整为 3 列或 2 列 */
@media (max-width: 1400px) {
  .bt-summary {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 992px) {
  .bt-summary {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.bt-metric {
  background: var(--el-fill-color-extra-light);
  border-radius: 8px;
  padding: 10px 12px;
}
.bt-metric__label {
  font-size: 14px;
  color: var(--el-text-color-secondary);
  margin-bottom: 4px;
}
.bt-metric__value {
  font-size: 18px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}
.bt-metric__value.is-profit {
  color: var(--el-color-success);
}
.bt-metric__value.is-loss {
  color: var(--el-color-danger);
}
.bt-metric__value--neutral {
  color: var(--el-color-warning);
}
.bt-metric__sub {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin-top: 2px;
}

.bt-chart {
  background: var(--el-fill-color-extra-light);
  border-radius: 8px;
  padding: 12px;
}
.bt-chart__title {
  font-size: 14px;
  font-weight: 600;
  margin-bottom: 8px;
}
.bt-chart__svg {
  width: 100%;
  height: 160px;
}

.bt-table {
  width: 100%;
}
.bt-table .is-profit {
  color: var(--el-color-success);
}
.bt-table .is-loss {
  color: var(--el-color-danger);
}

.bt-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.bt-section__title {
  font-size: 14px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

/* 对冲双腿回测 */
.bt-hedge__alert {
  --el-alert-bg-color: var(--el-color-primary-light-9);
}
.bt-hedge__desc {
  font-size: 12px;
  line-height: 1.5;
  margin-top: 2px;
}
.bt-hedge__meta {
  display: flex;
  gap: 16px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin-top: 4px;
}
.bt-hedge__legs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.bt-hedge__leg {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 10px;
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
  font-size: 12px;
}
.bt-hedge__leg-name {
  font-weight: 600;
  color: var(--el-text-color-primary);
}
.bt-hedge__replay {
  margin-top: 10px;
  border-top: 1px dashed var(--el-border-color);
  padding-top: 8px;
}
.bt-hedge__replay-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
  margin-bottom: 6px;
}
.bt-hedge__replay-target {
  font-weight: 400;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.bt-hedge__replay-empty {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.bt-hedge__leg-state {
  margin-left: 6px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.bt-hedge__replay-note {
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-secondary);
}

/* ══════════════════════════════════════════════════════════════════
 * 底部保存栏
 * ══════════════════════════════════════════════════════════════════ */
.save-footer {
  position: sticky;
  bottom: 0;
  display: flex;
  justify-content: flex-end;
  gap: 12px;
  padding: 16px 24px;
  margin-top: 8px;
  background: var(--el-bg-color);
  border-top: 1px solid var(--el-border-color);
  z-index: 10;
}

/* ══════════════════════════════════════════════════════════════════
 * 响应式
 * ══════════════════════════════════════════════════════════════════ */
@media (max-width: 1200px) {
  .config-layout {
    grid-template-columns: minmax(0, 1fr);
  }
  .config-right {
    position: static;
  }
  .backtest-card {
    min-height: 400px;
  }
  .inline-group--triple {
    gap: 16px;
  }
}

.text-warning {
  color: var(--el-color-warning);
  font-weight: 500;
}
</style>