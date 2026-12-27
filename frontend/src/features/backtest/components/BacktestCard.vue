<template>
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

    <div v-if="jobMessages.length" class="bt-messages">
      <div class="bt-messages__head">
        <span class="bt-messages__title">任务消息（{{ jobMessages.length }}）</span>
        <el-button size="small" text @click="clearJobMessages">清空</el-button>
      </div>
      <div class="bt-messages__list">
        <el-alert
          v-for="item in jobMessages"
          :key="item.id"
          class="bt-message-alert"
          :class="`is-${item.type}`"
          :type="item.type"
          :closable="true"
          show-icon
          @close="removeJobMessage(item.id)"
        >
          <template #title>
            <span class="bt-message__title">{{ item.title }}</span>
            <span class="bt-message__kind">
              {{ item.kind === 'download' ? '下载' : item.kind === 'backtest' ? '回测' : '提示' }}
            </span>
            <span class="bt-message__time">{{ item.time }}</span>
          </template>
          <div v-if="item.message" class="bt-message__text">{{ item.message }}</div>
        </el-alert>
      </div>
    </div>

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

    <pre
      v-if="backtestError && backtestLogsVisible"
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
      :description="downloadNotice && ['success', 'warning'].includes(downloadNotice.type) ? '数据已更新，点击下方「回测」用新数据重新回测' : '选择时间区间后，点击下方「回测」按钮查看结果'"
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
            {{ hedgeAlertTitle }}
          </template>
          <div class="bt-hedge__desc">
            {{ hedgeAlertDesc }}
          </div>
          <div class="bt-hedge__meta">
            <span v-if="backtestResult.hedge.temporary">草稿临时配置（未创建机器人）</span>
            <span v-if="backtestResult.hedge.group_name">对冲组：{{ backtestResult.hedge.group_name }}</span>
            <span v-if="backtestResult.hedge.max_pairs">最多对冲对数：{{ backtestResult.hedge.max_pairs }} 对</span>
            <span v-if="hedgePairTpText">单币对冲止盈：{{ hedgePairTpText }}</span>
            <span v-if="hedgePortfolioTpText">对冲组合止盈：{{ hedgePortfolioTpText }}</span>
            <span v-if="backtestResult.hedge.switch_enabled || backtestResult.hedge.pair_mode === 'switch_scan'">交易对：扫描换币（持仓钉住）</span>
            <span v-else-if="backtestResult.hedge.pair">固定交易对：{{ backtestResult.hedge.pair }}</span>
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
            {{ backtestResult.hedge.combo_replay.simulated ? '两级止盈/兜底仿真' : '联合止盈回放' }}：
            单对止盈 {{ backtestResult.hedge.combo_replay.pair_trigger_count || 0 }} 次 /
            裸腿超时 {{ backtestResult.hedge.combo_replay.naked_timeout_count || 0 }} 次 /
            组合止盈 {{ backtestResult.hedge.combo_replay.portfolio_trigger_count || 0 }} 次 /
            组合止损 {{ backtestResult.hedge.combo_replay.portfolio_sl_count || 0 }} 次
            （合计 {{ backtestResult.hedge.combo_replay.trigger_count || 0 }} 次）
            <span class="bt-hedge__replay-target">
              （最多 {{ backtestResult.hedge.combo_replay.max_pairs || backtestResult.hedge.max_pairs || 1 }} 对{{ backtestResult.hedge.combo_replay.target_profit ? `，组合目标 ${backtestResult.hedge.combo_replay.target_profit} USDT` : '' }}{{ backtestResult.hedge.combo_replay.simulated ? '' : '，已实现盈亏口径' }}）
            </span>
          </div>
          <div
            v-if="!(backtestResult.hedge.combo_replay.events || []).length"
            class="bt-hedge__replay-empty"
          >
            {{ backtestResult.hedge.combo_replay.simulated
              ? '回测区间内未触发单对止盈/裸腿超时/组合止盈/组合止损。'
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
            <el-table-column label="级别" width="90" align="center">
              <template #default="{ row }">
                <el-tag
                  :type="row.level === 'pair'
                    ? (row.subtype === 'naked_timeout' ? 'info' : 'warning')
                    : (row.subtype === 'stop_loss' ? 'danger' : 'success')"
                  size="small"
                >
                  {{ row.level === 'pair'
                    ? (row.subtype === 'naked_timeout' ? '裸腿超时' : '单对止盈')
                    : (row.subtype === 'stop_loss' ? '组合止损' : '组合止盈') }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="交易对" min-width="120">
              <template #default="{ row }">
                {{ row.pair || (row.round_pairs && (row.round_pairs.long || []).join(', ')) || '-' }}
              </template>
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
                <template v-if="row.level === 'pair'">
                  <span class="bt-hedge__leg-state">该对双腿</span>
                </template>
                <template v-else>
                  {{ (row.legs && row.legs.long && row.legs.long.current_pair) || '-' }}
                  <span class="bt-hedge__leg-state">
                    {{ row.legs && row.legs.long && row.legs.long.flat ? '空仓' : '持仓' }}
                  </span>
                </template>
              </template>
            </el-table-column>
            <el-table-column label="空腿" min-width="140">
              <template #default="{ row }">
                <template v-if="row.level === 'pair'">
                  <span class="bt-hedge__leg-state">该对双腿</span>
                </template>
                <template v-else>
                  {{ (row.legs && row.legs.short && row.legs.short.current_pair) || '-' }}
                  <span class="bt-hedge__leg-state">
                    {{ row.legs && row.legs.short && row.legs.short.flat ? '空仓' : '持仓' }}
                  </span>
                </template>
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

      <div v-if="equityCurve.length" class="bt-section bt-chart">
        <div class="bt-chart__head">
          <div class="bt-chart__title">回测资金曲线（含浮动盈亏）</div>
          <div class="bt-chart__range">
            <span>{{ equityStartLabel }}</span>
            <span class="bt-chart__range-sep">→</span>
            <span>{{ equityEndLabel }}</span>
            <span
              class="bt-chart__pnl"
              :class="profitClass(backtestResult.summary.final_balance - backtestResult.summary.starting_balance)"
            >
              {{ equityPnlText }}
            </span>
          </div>
        </div>
        <svg
          :viewBox="`0 0 ${chartWidth} ${chartHeight}`"
          class="bt-chart__svg"
          preserveAspectRatio="none"
        >
          <defs>
            <linearGradient :id="equityGradientId" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" :stop-color="equityLineColor" stop-opacity="0.35" />
              <stop offset="100%" :stop-color="equityLineColor" stop-opacity="0.02" />
            </linearGradient>
          </defs>
          <polygon
            v-if="equityAreaPoints"
            :points="equityAreaPoints"
            :fill="`url(#${equityGradientId})`"
            stroke="none"
          />
          <line
            v-if="equityZeroY !== null"
            :x1="10" :x2="chartWidth - 10"
            :y1="equityZeroY" :y2="equityZeroY"
            stroke="var(--el-text-color-secondary)"
            stroke-width="1"
            stroke-dasharray="3 3"
            opacity="0.5"
          />
          <polyline
            :points="equityCurvePoints"
            fill="none"
            :stroke="equityLineColor"
            stroke-width="2"
            stroke-linejoin="round"
            stroke-linecap="round"
          />
          <circle
            v-if="equityLastPoint"
            :cx="equityLastPoint.x" :cy="equityLastPoint.y" r="3"
            :fill="equityLineColor"
          />
          <text :x="10" :y="chartHeight - 2" font-size="9" fill="var(--el-text-color-secondary)">{{ equityMinLabel }}</text>
          <text :x="chartWidth - 10" :y="12" font-size="9" text-anchor="end" fill="var(--el-text-color-secondary)">{{ equityMaxLabel }}</text>
        </svg>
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
</template>

<script setup>
import { computed } from 'vue'
import { Loading, Calendar, InfoFilled, View, Download } from '@element-plus/icons-vue'

const props = defineProps({
  jobs: { type: Object, required: true },
})

// jobs 对象包含全部回测/下载状态与方法；模板原样引用各名字，
// 通过本地 computed 桥逐个还原。⚠️ bridge 的 get 必须解包 ref（jobs[key] 本身
// 是 ref 时模板拿到的是 ref 对象：v-if 恒真、Math.round(ref)=NaN）。
function bridge(key) {
  return computed({
    get: () => {
      const v = props.jobs[key]
      return v && typeof v === 'object' && 'value' in v ? v.value : v
    },
    set: (v) => {
      const target = props.jobs[key]
      if (target && typeof target === 'object' && 'value' in target) target.value = v
      else props.jobs[key] = v
    },
  })
}
const backtesting = bridge('backtesting')
const backtestResult = bridge('backtestResult')
const backtestJobId = bridge('backtestJobId')
const backtestStage = bridge('backtestStage')
const backtestPercent = bridge('backtestPercent')
const backtestElapsed = bridge('backtestElapsed')
const backtestError = bridge('backtestError')
const backtestErrorStage = bridge('backtestErrorStage')
const downloadingReport = bridge('downloadingReport')
const downloadingLogs = bridge('downloadingLogs')
const isAnyRunning = computed(() => props.jobs.isAnyRunning)
const backtestExcludedPairs = bridge('backtestExcludedPairs')
const backtestExcludedSummary = computed(() => props.jobs.backtestExcludedSummary)
const downloadExcludedPairs = bridge('downloadExcludedPairs')
const downloadExcludedSummary = computed(() => props.jobs.downloadExcludedSummary)
const downloadNotice = bridge('downloadNotice')
const jobMessages = bridge('jobMessages')
const removeJobMessage = (id) => props.jobs.removeJobMessage(id)
const clearJobMessages = () => props.jobs.clearJobMessages()
const downloading = bridge('downloading')
const downloadJobId = bridge('downloadJobId')
const downloadStage = bridge('downloadStage')
const downloadPercent = bridge('downloadPercent')
const downloadElapsed = bridge('downloadElapsed')
const downloadProgressCurrent = bridge('downloadProgressCurrent')
const downloadProgressTotal = bridge('downloadProgressTotal')
const downloadLogsVisible = bridge('downloadLogsVisible')
const downloadLogText = bridge('downloadLogText')
const downloadLogPanel = bridge('downloadLogPanel')
const backtestLogsVisible = bridge('backtestLogsVisible')
const backtestLogText = bridge('backtestLogText')
const backtestLogPanel = bridge('backtestLogPanel')
const rangePreset = bridge('rangePreset')
const backtestRange = bridge('backtestRange')
const customStart = bridge('customStart')
const customEnd = bridge('customEnd')
const displayRange = computed(() => props.jobs.displayRange)
// equityCurve/equityCurvePoints 在 jobs 中是 computed，必须走 bridge 解包，
// 否则模板拿到 computed 对象本身，.length 为 undefined → 资金曲线块永不渲染。
const equityCurve = bridge('equityCurve')
const equityCurvePoints = bridge('equityCurvePoints')
const hedgeLegTrades = (leg) => props.jobs.hedgeLegTrades(leg)
const hedgeLegProfit = (leg) => props.jobs.hedgeLegProfit(leg)
const hedgeLegProfitText = (leg) => props.jobs.hedgeLegProfitText(leg)
const hedgeTpText = (enabled, mode, ratio, amount) => {
  if (!enabled) return '关闭'
  if (String(mode || 'amount') === 'ratio') return `开启（${Number(ratio || 0).toFixed(2)}%）`
  return `开启（${Number(amount || 0).toFixed(2)} USDT）`
}
const hedgePairTpText = computed(() => {
  const h = backtestResult.value?.hedge
  if (!h) return ''
  return hedgeTpText(h.pair_tp_enabled, h.pair_tp_mode, h.pair_tp_ratio, h.pair_tp_amount)
    + (h.pair_tp_switch ? ' + 换币' : '')
})
const hedgePortfolioTpText = computed(() => {
  const h = backtestResult.value?.hedge
  if (!h) return ''
  return hedgeTpText(
    h.portfolio_tp_enabled, h.portfolio_tp_mode, h.portfolio_tp_ratio, h.portfolio_tp_amount
  ) + (h.portfolio_tp_switch ? ' + 换币' : '')
})
const hedgeAlertTitle = computed(() => {
  const h = backtestResult.value?.hedge
  if (!h) return ''
  const pairs = h.max_pairs ? `（最多 ${h.max_pairs} 对）` : ''
  if (h.switch_enabled) return `共享钱包多对双腿${pairs} + 两级止盈 + 换币仿真`
  if (h.combo_close_enabled) return `共享钱包多对双腿${pairs} + 两级止盈平仓（不换币）`
  return `共享钱包双腿固定单币${pairs}`
})
const hedgeAlertDesc = computed(() => {
  const h = backtestResult.value?.hedge
  if (!h) return ''
  if (h.switch_enabled) {
    return '单策略同时回测多空两腿，共享同一钱包/时钟/风险敞口；单币/组合两级止盈按本轮增量触发强平，空仓后按历史对冲评分轮换交易对（持仓钉住）。'
  }
  if (h.combo_close_enabled) {
    return '单策略同时回测多空两腿，共享同一钱包/时钟/风险敞口；单币/组合两级止盈按本轮增量触发强平，按配置不换币。'
  }
  return '单策略同时回测多空两腿，共享同一钱包/时钟/风险敞口；未启用两级止盈，不模拟平仓换币。'
})
// 策略配置已包含在下载的回测报告中，结果页不再重复展示（见 BacktestCard 模板）。
const handleBacktest = () => props.jobs.handleBacktest()
const handleCancelBacktest = () => props.jobs.handleCancelBacktest()
const handleDownloadData = () => props.jobs.handleDownloadData()
const handleCancelDownload = () => props.jobs.handleCancelDownload()
const handleDownloadBacktestReport = () => props.jobs.handleDownloadBacktestReport()
const handleDownloadBacktestLogs = () => props.jobs.handleDownloadBacktestLogs()
const toggleDownloadLogs = () => props.jobs.toggleDownloadLogs()
const toggleBacktestLogs = () => props.jobs.toggleBacktestLogs()
const handleDownloadLogScroll = () => props.jobs.handleDownloadLogScroll()
const handleBacktestLogScroll = () => props.jobs.handleBacktestLogScroll()
const onPresetChange = (v) => props.jobs.onPresetChange(v)
const onBacktestRangeChange = (v) => props.jobs.onBacktestRangeChange(v)
const onCustomDateChange = () => props.jobs.onCustomDateChange()
const disabledStartDate = (d) => props.jobs.disabledStartDate(d)
const disabledEndDate = (d) => props.jobs.disabledEndDate(d)
const formatElapsed = (s) => props.jobs.formatElapsed(s)
const profitClass = (val) => {
  if (val > 0) return 'is-profit'
  if (val < 0) return 'is-loss'
  return ''
}
const exitReasonLabel = (reason) => {
  if (!reason) return '-'
  const s = String(reason)
  if (s === 'stop_loss') return 'ROI 止损'
  if (s === 'time_stop') return '时间止损'
  if (s === 'grid_stop_lower') return '网格跌破下沿'
  if (s === 'grid_stop_upper') return '网格涨破上沿'
  if (s === 'grid_pair_tp') return '单币止盈全平'
  if (s === 'grid_reduce_full') return '网格止盈全平'
  if (s === 'grid_reduce_tail_cleanup') return '尾仓清理'
  if (s === 'grid_time_stop') return '网格时间止损'
  if (s === 'hedge_adverse_timeout') return '对冲逆势时间止损'
  if (s === 'hedge_leg_guard_loss') return '对冲单腿浮亏止损'
  if (s === 'force_exit') return '回测结束强平'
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
const chartWidth = 400
const chartHeight = 160

// 资金曲线：与 useBacktestJobs.equityCurvePoints 共用同一坐标映射（400x160, pad 10）
const CHART_PAD_X = 10
const CHART_PAD_Y = 10
const equityGradientId = 'bt-equity-gradient'

const _equityMeta = computed(() => {
  const pts = equityCurve.value
  if (!pts || pts.length < 2) return null
  const xs = pts.map((p) => p.x)
  const ys = pts.map((p) => p.y)
  const minX = Math.min(...xs)
  const maxX = Math.max(...xs)
  const minY = Math.min(...ys)
  const maxY = Math.max(...ys)
  const mapX = (x) => CHART_PAD_X + ((x - minX) / (maxX - minX || 1)) * (chartWidth - CHART_PAD_X * 2)
  const mapY = (y) => chartHeight - CHART_PAD_Y - ((y - minY) / (maxY - minY || 1)) * (chartHeight - CHART_PAD_Y * 2)
  return { pts, minX, maxX, minY, maxY, mapX, mapY }
})
const equityAreaPoints = computed(() => {
  const meta = _equityMeta.value
  if (!meta || !meta.pts.length) return ''
  const line = meta.pts.map((p) => `${meta.mapX(p.x).toFixed(1)},${meta.mapY(p.y).toFixed(1)}`).join(' ')
  const firstX = meta.mapX(meta.pts[0].x).toFixed(1)
  const lastX = meta.mapX(meta.pts[meta.pts.length - 1].x).toFixed(1)
  const baseY = (chartHeight - CHART_PAD_Y).toFixed(1)
  return `${line} ${lastX},${baseY} ${firstX},${baseY}`
})
const equityZeroY = computed(() => {
  const meta = _equityMeta.value
  if (!meta) return null
  const start = meta.pts[0].y
  if (start < meta.minY || start > meta.maxY) return null
  return Number(meta.mapY(start).toFixed(1))
})
const equityLineColor = computed(() => {
  const meta = _equityMeta.value
  if (!meta) return 'var(--el-color-primary)'
  const pnl = meta.pts[meta.pts.length - 1].y - meta.pts[0].y
  return pnl >= 0 ? 'var(--el-color-success)' : 'var(--el-color-danger)'
})
const equityLastPoint = computed(() => {
  const meta = _equityMeta.value
  if (!meta || !meta.pts.length) return null
  const last = meta.pts[meta.pts.length - 1]
  return { x: Number(meta.mapX(last.x).toFixed(1)), y: Number(meta.mapY(last.y).toFixed(1)) }
})
const _fmtMoney = (v) => (typeof v === 'number' && Number.isFinite(v) ? v.toFixed(2) : '-')
const _fmtTime = (ts) => {
  if (typeof ts !== 'number' || !Number.isFinite(ts)) return ''
  // equity_curve 的 x 为毫秒时间戳；逐笔回退时 x 为序号
  if (ts > 1e11) return new Date(ts).toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' })
  if (ts > 1e9) return new Date(ts * 1000).toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' })
  return `#${ts}`
}
const equityStartLabel = computed(() => {
  const meta = _equityMeta.value
  if (!meta) return ''
  const t = _fmtTime(meta.pts[0].x)
  return t ? `${t} · ${_fmtMoney(meta.pts[0].y)}` : _fmtMoney(meta.pts[0].y)
})
const equityEndLabel = computed(() => {
  const meta = _equityMeta.value
  if (!meta) return ''
  const last = meta.pts[meta.pts.length - 1]
  const t = _fmtTime(last.x)
  return t ? `${t} · ${_fmtMoney(last.y)}` : _fmtMoney(last.y)
})
const equityPnlText = computed(() => {
  const meta = _equityMeta.value
  if (!meta) return ''
  const pnl = meta.pts[meta.pts.length - 1].y - meta.pts[0].y
  return `${pnl >= 0 ? '+' : ''}${_fmtMoney(pnl)}`
})
const equityMinLabel = computed(() => (_equityMeta.value ? _fmtMoney(_equityMeta.value.minY) : ''))
const equityMaxLabel = computed(() => (_equityMeta.value ? _fmtMoney(_equityMeta.value.maxY) : ''))
</script>

<style scoped>
.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.bt-metric__info {
  color: var(--el-text-color-placeholder);
  cursor: help;
  font-size: 13px;
}

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.backtest-card {
  border-radius: 12px;
}

.backtest-card :deep(.el-card__header) {
  padding: 10px 16px 12px;
  background: var(--el-fill-color-light);
}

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

.bt-messages {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 8px;
}
.bt-messages__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.bt-messages__title {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}
.bt-messages__list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 280px;
  overflow: auto;
}
.bt-message-alert {
  margin-bottom: 0;
}
.bt-message__title {
  font-weight: 600;
  margin-right: 8px;
}
.bt-message__kind {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  border: 1px solid var(--el-border-color);
  border-radius: 4px;
  padding: 1px 5px;
  margin-right: 8px;
}
.bt-message__time {
  font-size: 12px;
  color: var(--el-text-color-placeholder);
  font-variant-numeric: tabular-nums;
}
.bt-message__text {
  font-size: 13px;
  line-height: 1.5;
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
.bt-chart__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.bt-chart__title {
  font-size: 14px;
  font-weight: 600;
}
.bt-chart__range {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.bt-chart__range-sep {
  opacity: 0.6;
}
.bt-chart__pnl {
  font-weight: 600;
}
.bt-chart__pnl.is-profit { color: var(--el-color-success); }
.bt-chart__pnl.is-loss { color: var(--el-color-danger); }
.bt-chart__svg {
  width: 100%;
  height: 180px;
  display: block;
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

.bt-table {
  width: 100%;
}
.bt-table .is-profit {
  color: var(--el-color-success);
}
.bt-table .is-loss {
  color: var(--el-color-danger);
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
</style>
