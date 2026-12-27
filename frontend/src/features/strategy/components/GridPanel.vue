<template>
  <div class="grid-panel">
    <!-- 统一固定 label 宽度，保证所有输入框纵向对齐 -->
    <el-form size="small" class="compact-form" label-width="120px">

    <!-- ── 1. 价格区间 ── -->
    <div class="section-block">
      <div class="section-header">
        <div class="section-title">价格区间</div>

        <!-- 多因子模式下的智能策略切换 -->
        <div v-if="isScanner" class="smart-range-inline">
          <span class="smart-label">区间策略：</span>
          <el-radio-group v-model="config.grid.smart_range_mode" size="small">
            <el-radio-button value="aggressive">激进 (7天)</el-radio-button>
            <el-radio-button value="moderate">稳健 (30天)</el-radio-button>
            <el-radio-button value="conservative">保守 (90天)</el-radio-button>
          </el-radio-group>
          <span class="current-price-tip">选中后将按各币种历史极值独立配置</span>
        </div>

        <!-- 单币模式下的智能填入 -->
        <div v-else class="smart-range-inline">
          <span class="smart-label">智能填入：</span>
          <el-button-group>
            <el-button size="small" :loading="loadingSuggest === 7" @click="applySuggest(7)">激进(7天)</el-button>
            <el-button size="small" :loading="loadingSuggest === 30" @click="applySuggest(30)">稳健(30天)</el-button>
            <el-button size="small" :loading="loadingSuggest === 90" @click="applySuggest(90)">保守(90天)</el-button>
          </el-button-group>
          <span v-if="lastSuggestInfo" class="current-price-tip">{{ lastSuggestInfo }}</span>
        </div>
      </div>

      <!-- 绝对价格输入框，多因子模式下隐藏（区间由扫描结果决定）；
           自适应区间不再接管边界，仅缩放加仓间距，手动模式下限价输入仍然生效 -->
      <div class="form-row" v-if="!isScanner">
        <el-form-item label="网格下限价" class="form-item-half">
          <el-input-number v-model="config.grid.lower_price" :min="0" :step="100" controls-position="right" class="num-input" :precision="priceInputPrecision" />
        </el-form-item>
        <el-form-item label="网格上限价" class="form-item-half">
          <el-input-number v-model="config.grid.upper_price" :min="0" :step="100" controls-position="right" class="num-input" :precision="priceInputPrecision" />
        </el-form-item>
      </div>
    </div>

      <!-- ── 2. 网格参数 ── -->
      <div class="section-block">
        <div class="section-header">
          <div class="section-title">网格参数</div>
        </div>

        <!-- 第一行：网格数量 & 最大持仓网格 -->
        <div class="form-row">
          <el-form-item label="网格数量" class="form-item-half">
            <el-input-number
              v-model="config.grid.grid_count"
              :min="2" :max="isScanner ? undefined : 200" :step="1"
              controls-position="right" class="num-input"
              @change="onGridCountChange"
            />
          </el-form-item>

          <!-- ★ 单独为此项设置更宽的 label，防止文字挤行 -->
          <el-form-item label="最大持仓网格" class="form-item-half">
            <div class="input-with-icon">
              <el-input-number
                v-model="config.grid.max_open_grids"
                :min="1"
                :max="config.grid.grid_count"
                :step="1"
                controls-position="right"
                class="num-input"
              />
              <el-tooltip placement="top" effect="dark"
                content="同时持有的最大未止盈网格数量，调小可限制单边行情下的敞口">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 第二行：间距算法 & K线周期 -->
        <div class="form-row">
          <el-form-item label="间距算法" class="form-item-half">
            <el-select v-model="config.grid.spacing_algo" class="flex-input">
              <el-option label="等差" value="arithmetic" />
              <el-option label="等比" value="geometric" />
            </el-select>
          </el-form-item>
          <el-form-item label="K 线周期" class="form-item-half">
            <el-select v-model="config.timeframe" class="flex-input" @change="onTimeframeChange">
              <el-option label="1m"  value="1m" />
              <el-option label="3m"  value="3m" />
              <el-option label="5m"  value="5m" />
              <el-option label="15m" value="15m" />
              <el-option label="30m" value="30m" />
            </el-select>
          </el-form-item>
        </div>

        <!-- 第三行：网格成交模式 -->
        <div class="form-row">
          <el-form-item label="网格成交模式" class="form-item-full">
            <div class="scalp-mode-box">
              <div class="input-with-icon">
                <el-radio-group v-model="gridMode" size="small">
                  <el-radio-button value="classic">经典网格</el-radio-button>
                  <el-radio-button value="scalping">高频剥头皮</el-radio-button>
                  <el-radio-button value="follow">持仓跟随</el-radio-button>
                </el-radio-group>
                <template v-if="gridMode !== 'classic'">
                  <span class="smart-label">每格止盈</span>
                  <el-input-number
                    v-model="config.grid.tp_per_grid_pct"
                    :min="0.01" :max="20" :step="0.1" :precision="2"
                    controls-position="right" class="num-input"
                  />
                  <span class="unit-text">%</span>
                </template>
                <el-tooltip placement="top" effect="dark">
                  <template #content>
                    经典网格（默认）：止盈 = 网格步长，加仓与减仓同一格距，<br/>
                    减仓成交后按成交价回补，接近交易所固定网格。<br/>
                    高频剥头皮：止盈 = 建仓价 × 百分比，成交更频繁；<br/>
                    减仓成交后按成交价回补，需注意手续费/点差。<br/>
                    持仓跟随：减仓成交后加仓锚点跟随下一剩余格，<br/>
                    真空带更小、利用率更高；跳空时会回退为成交价。<br/>
                    已有持仓：保存重启后止盈口径生效；加仓锚点在下一次策略调整时迁移，<br/>
                    若会立即补加则先回退到当前价，避免切换瞬间下单。
                  </template>
                  <el-icon class="section-label__info"><InfoFilled /></el-icon>
                </el-tooltip>
              </div>
              <div v-if="gridModeHint" class="inline-hint" :class="gridModeHintClass">
                <el-icon>
                  <WarningFilled v-if="classicDynamicStepWarning" />
                  <InfoFilled v-else />
                </el-icon>
                {{ gridModeHint }}
              </div>
            </div>
          </el-form-item>
        </div>

        <!-- 第四行：动态加仓步长 -->
        <div class="form-row">
          <el-form-item label="动态加仓步长" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.dynamic_step_enable" />
              <el-input-number
                v-model="config.grid.dynamic_step_factor"
                :min="0" :max="2" :step="0.05" :precision="2"
                controls-position="right" class="num-input"
                :disabled="!config.grid.dynamic_step_enable"
              />
              <el-tooltip placement="top" effect="dark">
                <template #content>
                  连续加仓时自动加宽加仓间距：mult = 1 + 系数 × 持仓格数^1.5<br/>
                  每次减仓（止盈/手动）回退一阶计数；手动全平、单币止盈、<br/>
                  全局止损、空仓后完全复位。仅影响加仓，减仓步长不变
                </template>
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>

          <!-- 加仓金额衰减（倒金字塔） -->
          <el-form-item label="加仓金额衰减" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.add_size_decay_enable" />
              <el-input-number
                v-model="config.grid.add_size_decay_factor"
                :min="0.1" :max="1" :step="0.05" :precision="2"
                controls-position="right" class="num-input"
                :disabled="!config.grid.add_size_decay_enable"
              />
              <el-tooltip placement="top" effect="dark">
                <template #content>
                  倒金字塔资金递减：单次加仓保证金 = 基础金额 × 系数^加仓计数<br/>
                  例如系数 0.9：第 1 次加仓 ×0.9，第 2 次 ×0.81，越深越小；<br/>
                  每次减仓回退一阶计数后自动回升。仅影响加仓，首仓/减仓不变
                </template>
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 第四组：加仓冷却 -->
        <div class="form-row">
          <el-form-item label="加仓冷却时间" class="form-item-half">
            <div class="input-with-icon">
              <el-input-number
                v-model="config.grid.add_cooldown_minutes"
                :min="0" :max="1440" :step="1" :precision="1"
                controls-position="right" class="num-input"
              />
              <span class="unit-text">分钟</span>
              <el-tooltip placement="top" effect="dark">
                <template #content>
                  即使价格击穿加仓线，距上一次建仓/加仓成交不足该时间时忽略本次加仓；<br/>
                  冷却结束后价格仍在线下方则立刻补加（暂缓而非跳过）。<br/>
                  0 = 关闭。减仓止盈不受冷却影响
                </template>
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>
      </div>

      <!-- ── 3. 保证金占用 ── -->
      <div class="section-block">
        <div class="section-header">
          <div class="section-title">保证金占用</div>
        </div>

        <div class="form-row">
          <!-- 单交易对最大保证金占用率 -->
          <el-form-item label="单交易对占用率" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.pair_margin_limit_enable" />
              <el-input-number
                v-if="config.grid.pair_margin_limit_enable"
                v-model="config.grid.pair_margin_ratio"
                :min="0.1" :max="100" :step="1" :precision="1"
                controls-position="right" class="num-input"
              />
              <span v-if="config.grid.pair_margin_limit_enable" class="unit-text">%</span>
              <el-tooltip placement="top" effect="dark">
                <template #content>
                  单个交易对的保证金占用超过「机器人可用资金 × 占用率」时，<br/>
                  该交易对停止加仓（默认上限 10%）
                </template>
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>

          <!-- 对冲模式：单腿保证金占用上限（相对该对腿预算） -->
          <el-form-item v-if="isScanner && isHedgeMode" label="单腿保证金(%)" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="hedgeLegMaxMarginOn" />
              <el-input-number
                v-if="hedgeLegMaxMarginOn"
                v-model="config.grid.hedge_leg_max_margin_ratio"
                :min="1" :step="5" :controls="false" class="num-input"
              />
              <span v-if="hedgeLegMaxMarginOn" class="unit-text">%</span>
              <el-tooltip placement="top" effect="dark" content="单腿保证金占用上限：达到该对腿预算的百分比时暂停加仓；关闭时不生效">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>

          <!-- 所有持仓最大保证金占用比例（仅多因子模式：手动模式单币无需总量限制） -->
          <el-form-item v-if="isScanner && !isHedgeMode" label="全部持仓占用率" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.total_margin_limit_enable" />
              <el-input-number
                v-if="config.grid.total_margin_limit_enable"
                v-model="config.grid.total_margin_ratio"
                :min="0" :max="1000" :step="1" :precision="1"
                controls-position="right" class="num-input"
                placeholder="自动"
                @change="onTotalRatioManual"
              />
              <span v-if="config.grid.total_margin_limit_enable" class="unit-text">%</span>
              <el-tooltip placement="top" effect="dark">
                <template #content>
                  全部持仓的保证金占用超过「机器人可用资金 × 占用率」时，<br/>
                  所有交易对停止加仓。启用后自动 = 单交易对占用率 × 最大持仓数<br/>
                  （当前自动值 ≈ {{ totalMarginAutoRatio.toFixed(1) }}%），手动输入后不再自动调整
                </template>
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 弹性仓位（仅多因子模式：僵尸仓位派生扩张槽位） -->
        <div v-if="isScanner && !isHedgeMode" class="form-row">
          <el-form-item label="弹性仓位" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.elastic_slots.enable" />
              <el-tooltip placement="top" effect="dark">
                <template #content>
                  当有持仓长期失效（僵尸仓位）时，允许临时突破基础最大持仓数开新仓<br/>
                  扫描模式下仅对评分 ≥ 60 的币种开放扩张槽位；全仓占用率超限时自然拦截<br/>
                  扩张仅放宽新开仓，不强平既有持仓；僵尸仓位退出后有效上限自然回落
                </template>
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>

          <el-form-item label="扩张上限" class="form-item-half">
            <div class="input-with-icon">
              <el-input-number
                v-model="config.grid.elastic_slots.max_expand"
                :min="1" :max="5" :step="1" :precision="0"
                controls-position="right" class="num-input"
                :disabled="!config.grid.elastic_slots.enable"
              />
              <el-tooltip placement="top" effect="dark" content="允许超出「最大持仓数」的仓位数；保存后 实际可持仓数量 = 最大持仓数 + 扩张上限">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <div v-if="isScanner && !isHedgeMode && config.grid.elastic_slots.enable" class="form-row">
          <el-form-item label="僵尸仓位判定(天)" class="form-item-half">
            <div class="input-with-icon">
              <el-input-number
                v-model="elasticIdleDays"
                :min="1" :max="365" :step="1" :precision="0"
                controls-position="right" class="num-input"
              />
              <el-tooltip placement="top" effect="dark" content="距上次加仓/减仓成交超过该天数，且浮亏中或处于趋势/EMA 阻断，视为僵尸仓位">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>
      </div>

<!-- ── 4. 止盈止损 ── -->
      <div class="section-block">
        <div class="section-header">
          <div class="section-title">止盈止损</div>
        </div>

        <div class="form-row">
          <!-- 单交易对整体止盈开关（仅多因子筛选模式显示，手动模式由机器人风控止盈兜底） -->
          <el-form-item v-if="isScanner && !isHedgeMode" label="单币止盈" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.pair_tp_enabled" />
              <el-tooltip
                placement="top"
                effect="dark"
                content="单个交易对本轮累计净利（已实现网格利润 + 当前浮盈）达到阈值时，市价全平该币种仓位；若开启动态白名单，将自动扫描切换新币种"
              >
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 开启单币止盈后的阈值配置区（仅多因子筛选模式） -->
        <div v-if="isScanner && !isHedgeMode && config.grid.pair_tp_enabled" class="pair-tp-subbox">
          <div class="pair-tp-row">
            <el-radio-group v-model="config.grid.pair_tp_mode" size="small">
              <el-radio-button value="ratio">收益率 (%)</el-radio-button>
              <el-radio-button value="amount">金额 (USDT)</el-radio-button>
            </el-radio-group>

            <div class="pair-tp-input-group">
              <span class="smart-label">止盈阈值：</span>
              <el-input-number
                v-if="config.grid.pair_tp_mode === 'amount'"
                v-model="config.grid.pair_tp_amount"
                :min="0.1"
                :step="1"
                :precision="2"
                controls-position="right"
                class="num-input"
              />
              <el-input-number
                v-else
                v-model="config.grid.pair_tp_ratio"
                :min="0.1"
                :step="0.5"
                :precision="2"
                controls-position="right"
                class="num-input"
              />
              <span class="unit-text">
                {{ config.grid.pair_tp_mode === 'amount' ? 'USDT' : '%' }}
              </span>
            </div>

            <span v-if="isPairTpTooLow" class="grid-preview-warn">
              <el-icon><WarningFilled /></el-icon>
              止盈阈值过低，可能无法覆盖市价全平手续费
            </span>
            <span v-else class="current-price-tip">
              {{ pairTpHintText }}
            </span>
          </div>
        </div>

        <!-- 对冲止盈与止损（单币 / 组合两级，开关 + 参数卡片并排） -->
        <div v-if="isScanner && isHedgeMode" class="hedge-config">
          <div class="form-row hedge-config__switches">
            <el-form-item label="单币对冲止盈" class="form-item-half">
              <div class="input-with-icon">
                <el-switch v-model="config.grid.hedge_pair_tp_enabled" />
                <el-tooltip placement="top" effect="dark" content="同一交易对多空两腿合并的本轮净利（本轮已实现+浮盈）达到阈值时，市价全平该交易对双腿">
                  <el-icon class="section-label__info"><InfoFilled /></el-icon>
                </el-tooltip>
              </div>
            </el-form-item>
            <el-form-item label="对冲组合止盈" class="form-item-half">
              <div class="input-with-icon">
                <el-switch v-model="config.grid.hedge_portfolio_tp_enabled" />
                <el-tooltip placement="top" effect="dark" content="整个对冲组合所有交易对合并的本轮净利达到阈值时，市价全平全部持仓">
                  <el-icon class="section-label__info"><InfoFilled /></el-icon>
                </el-tooltip>
              </div>
            </el-form-item>
            <el-form-item label="对冲组合止损" class="form-item-half">
              <div class="input-with-icon">
                <el-switch v-model="config.grid.hedge_portfolio_sl_enabled" />
                <el-tooltip placement="top" effect="dark" content="整个对冲组合本轮亏损达到阈值时，市价全平全部持仓（尾部兜底，不换币）">
                  <el-icon class="section-label__info"><InfoFilled /></el-icon>
                </el-tooltip>
              </div>
            </el-form-item>
          </div>

          <div
            v-if="config.grid.hedge_pair_tp_enabled || config.grid.hedge_portfolio_tp_enabled || config.grid.hedge_portfolio_sl_enabled"
            class="hedge-config__grid"
          >
            <div v-if="config.grid.hedge_pair_tp_enabled" class="hedge-tp-card">
              <div class="hedge-tp-card__title">单币对冲止盈</div>
              <div class="hedge-tp-card__row">
                <el-radio-group v-model="config.grid.hedge_pair_tp_mode" size="small">
                  <el-radio-button value="ratio">收益率 (%)</el-radio-button>
                  <el-radio-button value="amount">金额 (USDT)</el-radio-button>
                </el-radio-group>
              </div>
              <div class="hedge-tp-card__row">
                <span class="smart-label hedge-tp-card__label">止盈阈值</span>
                <el-input-number
                  v-if="config.grid.hedge_pair_tp_mode === 'amount'"
                  v-model="config.grid.hedge_pair_tp_amount"
                  :min="0.1" :step="1" :precision="2"
                  controls-position="right" class="num-input"
                />
                <el-input-number
                  v-else
                  v-model="config.grid.hedge_pair_tp_ratio"
                  :min="0.1" :step="0.5" :precision="2"
                  controls-position="right" class="num-input"
                />
                <span class="unit-text">{{ config.grid.hedge_pair_tp_mode === 'amount' ? 'USDT' : '%' }}</span>
              </div>
            </div>

            <div v-if="config.grid.hedge_portfolio_tp_enabled" class="hedge-tp-card">
              <div class="hedge-tp-card__title">对冲组合止盈</div>
              <div class="hedge-tp-card__row">
                <el-radio-group v-model="config.grid.hedge_portfolio_tp_mode" size="small">
                  <el-radio-button value="ratio">收益率 (%)</el-radio-button>
                  <el-radio-button value="amount">金额 (USDT)</el-radio-button>
                </el-radio-group>
              </div>
              <div class="hedge-tp-card__row">
                <span class="smart-label hedge-tp-card__label">止盈阈值</span>
                <el-input-number
                  v-if="config.grid.hedge_portfolio_tp_mode === 'amount'"
                  v-model="config.grid.hedge_portfolio_tp_amount"
                  :min="0.1" :step="1" :precision="2"
                  controls-position="right" class="num-input"
                />
                <el-input-number
                  v-else
                  v-model="config.grid.hedge_portfolio_tp_ratio"
                  :min="0.1" :step="0.5" :precision="2"
                  controls-position="right" class="num-input"
                />
                <span class="unit-text">{{ config.grid.hedge_portfolio_tp_mode === 'amount' ? 'USDT' : '%' }}</span>
              </div>
            </div>

            <div v-if="config.grid.hedge_portfolio_sl_enabled" class="hedge-tp-card">
              <div class="hedge-tp-card__title">对冲组合止损（尾部兜底）</div>
              <div class="hedge-tp-card__row">
                <el-radio-group v-model="config.grid.hedge_portfolio_sl_mode" size="small">
                  <el-radio-button value="ratio">收益率 (%)</el-radio-button>
                  <el-radio-button value="amount">金额 (USDT)</el-radio-button>
                </el-radio-group>
              </div>
              <div class="hedge-tp-card__row">
                <span class="smart-label hedge-tp-card__label">止损阈值</span>
                <el-input-number
                  v-if="config.grid.hedge_portfolio_sl_mode === 'amount'"
                  v-model="config.grid.hedge_portfolio_sl_amount"
                  :min="0.1" :step="10" :precision="2"
                  controls-position="right" class="num-input"
                />
                <el-input-number
                  v-else
                  v-model="config.grid.hedge_portfolio_sl_ratio"
                  :min="0.1" :step="1" :precision="2"
                  controls-position="right" class="num-input"
                />
                <span class="unit-text">{{ config.grid.hedge_portfolio_sl_mode === 'amount' ? 'USDT' : '%' }}</span>
              </div>
            </div>
          </div>
        </div>

        <!-- 行2（所有模式）：超时释放一格 -->
        <div class="form-row">
          <el-form-item label="超时释放" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.time_stop.enable" />
              <el-tooltip
                placement="top"
                effect="dark"
                content="长时间无成交时，每次释放最早的浮亏格走减仓；释放成交后重新计时，再超时再释放下一格"
              >
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>

          <el-form-item label="空闲时长(h)" class="form-item-half">
            <div class="input-with-icon">
              <el-input-number
                v-model="config.grid.time_stop.timeout_hours"
                :min="1" :step="24" :precision="1"
                controls-position="right" class="num-input"
                :disabled="!config.grid.time_stop.enable"
              />
              <el-tooltip
                placement="top"
                effect="dark"
                content="距上次成交（加仓/减仓）超过该小时数视为超时；任何成交都会重置计时"
              >
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>


        <!-- 做多：跌破下沿止损 -->
        <el-form-item v-if="direction === 'long'" label="跌破下沿止损" class="form-item-half">
          <div class="input-with-icon">
            <el-switch v-model="config.grid.stop_below_lower" />
            <el-tooltip placement="top" effect="dark" content="价格跌破下沿时，清空所有持仓并停止机器人">
              <el-icon class="section-label__info"><InfoFilled /></el-icon>
            </el-tooltip>
          </div>
        </el-form-item>

        <!-- 做空：突破上沿止损 -->
        <el-form-item v-else label="突破上沿止损" class="form-item-half">
          <div class="input-with-icon">
            <el-switch v-model="config.grid.stop_above_upper" />
            <el-tooltip placement="top" effect="dark" content="价格突破上沿时，清空所有持仓并停止机器人">
              <el-icon class="section-label__info"><InfoFilled /></el-icon>
            </el-tooltip>
          </div>
        </el-form-item>
      </div>

      <!-- ── 5. 启动模式 ── -->
      <div class="section-block">
        <div class="section-header">
          <div class="section-title">启动模式</div>
        </div>

        <div class="form-row">
          <el-form-item label="启动模式" class="form-item-full">
            <div class="input-with-icon">
              <el-radio-group v-model="config.grid.start_mode">
                <el-radio-button value="grid">网格触发</el-radio-button>
                <!-- 多因子/对冲为多币种场景，单一触发价无意义，仅手动模式可用 -->
                <el-radio-button v-if="!isScanner" value="trigger">触发价启动</el-radio-button>
                <el-radio-button value="immediate">立即启动</el-radio-button>
              </el-radio-group>
              <el-tooltip placement="top" effect="dark">
                <template #content>
                  <template v-if="config.grid.start_mode === 'grid'">
                    价格跌到最近的买格（多头）/ 涨到最近的卖格（空头）时，自动买入首仓；<br/>
                    多因子模式开启信号驱动换币时，信号出现即按评分缓存准入，不再等定时刷新
                  </template>
                  <template v-else-if="config.grid.start_mode === 'trigger'">
                    价格跌破（多头）/ 突破（空头）触发价时，买入首仓并启动网格。<br/>
                    <span style="color: #e6a23c;">若机器人启动时价格已在触发价下方（多头）/ 上方（空头），需等价格重新穿越触发价才会开仓。</span>
                  </template>
                  <template v-else>
                    机器人启动后，以当前价立即买入首仓
                  </template>
                </template>
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <div class="form-row" v-if="!isScanner && config.grid.start_mode === 'trigger'">
          <el-form-item label="触发价格" class="form-item-full">
            <div class="input-with-hint" style="flex-direction: row; align-items: center; gap: 12px;">
              <el-input-number
                v-model="config.grid.trigger_price"
                :min="0" :step="10"
                controls-position="right"
                class="num-input"
                :precision="priceInputPrecision"
                :class="triggerPriceError ? 'is-error' : ''"
              />
              <div v-if="triggerPriceTip" class="inline-hint" :class="triggerPriceError ? 'is-error' : 'is-info'">
                <el-icon class="section-label__info">
                  <WarningFilled v-if="triggerPriceError" />
                  <InfoFilled v-else />
                </el-icon>
                {{ triggerPriceTip }}
              </div>
            </div>
          </el-form-item>
        </div>
      </div>

      <!-- ── 6. 高级选项 ── -->
      <div class="section-block">
        <div class="section-header">
          <div class="section-title">高级选项</div>
        </div>

        <!-- 行1（所有模式）：入场行为 + 自适应区间 -->
        <div class="form-row">
          <el-form-item label="网格平仓后入场" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.restart_after_all_tp" />
              <el-tooltip placement="top" effect="dark" content="当所有网格仓位全部止盈平仓后，如果价格继续上涨/下跌，不等待回落，直接以当前价再次买入首仓">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>

          <el-form-item label="自适应区间" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.adaptive_range_enable" />
              <el-tooltip placement="top" effect="dark" content="根据波动率（ATR）动态调整加仓间距：波动加剧时加仓更稀疏，平缓时保持基准间距（只扩大不缩小）。不改变网格上下限，减仓间距不受影响">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 行2（多因子非对冲）：动态白名单 + 刷新间隔 -->
        <div v-if="isScanner && !isHedgeMode" class="form-row">
          <el-form-item label="动态白名单" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.dynamic_whitelist" />
              <el-tooltip placement="top" effect="dark" content="平仓后或按设定间隔自动重新扫描；白名单按目标筛选数量（最优模式每轮 1 个达标最高分）逐步累积到最大持仓数，已持仓币钉住，未持仓币可被更优候选替换">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>

          <el-form-item label="刷新间隔(h)" class="form-item-half">
            <div class="input-with-icon">
              <el-input-number
                v-model="config.grid.dynamic_whitelist_interval_hours"
                :min="0" :max="24" :step="1" :precision="0"
                controls-position="right" class="num-input"
                :disabled="!config.grid.dynamic_whitelist"
              />
              <el-tooltip placement="top" effect="dark" content="定时重新扫描换币的间隔（小时），默认 2h；设为 0 则仅在平仓时触发。开启信号驱动换币后此项仅为后台评分兜底刷新，建议 ≥6h">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 行3（多因子非对冲）：信号驱动换币 -->
        <template v-if="isScanner && !isHedgeMode">
          <div class="signal-driven-block">
            <div class="signal-driven-head">
              <span class="signal-driven-title">信号驱动换币</span>
              <div class="input-with-icon">
                <el-switch v-model="config.grid.signal_driven_entry_enable" />
                <el-tooltip placement="top" effect="dark">
                  <template #content>
                    开启后，开仓信号（网格触发/立即启动）出现即按扫描评分缓存即时准入，<br/>
                    不再等待定时刷新或平仓扫描；评分过期时异步触发定向补扫，<br/>
                    不阻塞其他已缓存交易对的信号。关闭则回到旧的定时+平仓扫描模式。
                  </template>
                  <el-icon class="section-label__info"><InfoFilled /></el-icon>
                </el-tooltip>
              </div>
            </div>
            <div class="form-row">
              <el-form-item label="候选池倍数" class="form-item-half">
                <div class="input-with-icon">
                  <el-input-number
                    v-model="config.grid.signal_candidate_pool_mult"
                    :min="1" :max="10" :step="1" :precision="0"
                    controls-position="right" class="num-input"
                    :disabled="!config.grid.signal_driven_entry_enable"
                  />
                  <span class="unit-text">×</span>
                  <el-tooltip placement="top" effect="dark" content="扫描维护的候选池大小 = 最大持仓数 × 本倍数；候选池外的信号触发定向补扫后下根 K 再判">
                    <el-icon class="section-label__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
              </el-form-item>
              <el-form-item label="准入最低评分" class="form-item-half">
                <div class="input-with-icon">
                  <el-input-number
                    v-model="config.grid.signal_min_score"
                    :min="0" :max="100" :step="1" :precision="1"
                    controls-position="right" class="num-input"
                    :disabled="!config.grid.signal_driven_entry_enable"
                  />
                  <el-tooltip placement="top" effect="dark" content="信号出现时该交易对扫描评分低于此值不开仓；无评分缓存时放行并触发一次补扫">
                    <el-icon class="section-label__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
              </el-form-item>
            </div>
            <div class="form-row">
              <el-form-item label="评分有效期(h)" class="form-item-half">
                <div class="input-with-icon">
                  <el-input-number
                    v-model="config.grid.signal_score_ttl_hours"
                    :min="1" :max="72" :step="1" :precision="1"
                    controls-position="right" class="num-input"
                    :disabled="!config.grid.signal_driven_entry_enable"
                  />
                  <el-tooltip placement="top" effect="dark" content="扫描评分缓存超过该时长视为过期：该信号不开仓，并异步触发定向补扫；不影响其他对">
                    <el-icon class="section-label__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
              </el-form-item>
              <el-form-item label="同对冷却(h)" class="form-item-half">
                <div class="input-with-icon">
                  <el-input-number
                    v-model="config.grid.signal_pair_cooldown_hours"
                    :min="0" :max="72" :step="1" :precision="1"
                    controls-position="right" class="num-input"
                    :disabled="!config.grid.signal_driven_entry_enable"
                  />
                  <el-tooltip placement="top" effect="dark" content="同一交易对触发定向补扫后的冷却时长，防立即启动模式每根 K 信号把扫描打爆；0=不冷却">
                    <el-icon class="section-label__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
              </el-form-item>
            </div>
            <div class="form-row">
              <el-form-item label="信号保鲜期(根K)" class="form-item-half">
                <div class="input-with-icon">
                  <el-input-number
                    v-model="config.grid.signal_fresh_bars"
                    :min="0" :max="10" :step="1" :precision="0"
                    controls-position="right" class="num-input"
                    :disabled="!config.grid.signal_driven_entry_enable"
                  />
                  <el-tooltip placement="top" effect="dark" content="信号根 K 未开成时，允许在后续 N 根 K 内补开；超过则放弃，防位置已失效还追">
                    <el-icon class="section-label__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
              </el-form-item>
              <el-form-item label="价格漂移上限(格)" class="form-item-half">
                <div class="input-with-icon">
                  <el-input-number
                    v-model="config.grid.signal_max_drift_steps"
                    :min="0" :max="5" :step="0.5" :precision="1"
                    controls-position="right" class="num-input"
                    :disabled="!config.grid.signal_driven_entry_enable"
                  />
                  <el-tooltip placement="top" effect="dark" content="补开时现价偏离触发价超过该网格步数则放弃，避免追价">
                    <el-icon class="section-label__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
              </el-form-item>
            </div>
            <div class="form-row">
              <el-form-item label="平仓后先选信号" class="form-item-half">
                <div class="input-with-icon">
                  <el-switch v-model="config.grid.signal_close_pick_fresh_first" :disabled="!config.grid.signal_driven_entry_enable" />
                  <el-tooltip placement="top" effect="dark" content="平仓完全退出后，若候选池内有保鲜期内的新鲜信号则直接开新仓、不触发全量扫描；无新鲜信号才扫全池选币">
                    <el-icon class="section-label__info"><InfoFilled /></el-icon>
                  </el-tooltip>
                </div>
              </el-form-item>
            </div>
          </div>
        </template>

        <!-- 止盈后换币 + 换币评分增益 -->
        <div v-if="isScanner && isHedgeMode" class="form-row hedge-config__row">
          <el-form-item label="止盈后换币" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.hedge_tp_switch" />
              <el-tooltip placement="top" effect="dark" content="单币对冲止盈或对冲组合止盈达标平仓后，立即扫描并轮换交易对；关闭则原地等待重新开仓">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
          <el-form-item label="换币评分增益" class="form-item-half">
            <div class="input-with-icon">
              <el-input-number v-model="config.grid.hedge_swap_min_score_gain" :min="0" :step="1" :precision="1" :controls="false" class="num-input hedge-guard-input" />
              <el-tooltip placement="top" effect="dark" content="新对评分需高出被换对至少该增益才换币；0=关闭。不满足时原地重置，避免高频换手">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 定时换币 + 间隔 -->
        <div v-if="isScanner && isHedgeMode" class="form-row hedge-config__row">
          <el-form-item label="定时换币" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="hedgeTimedSwapOn" />
              <el-tooltip placement="top" effect="dark" content="按设定间隔扫描对冲评分榜并轮换未持仓交易对（持仓对钉住）；关闭则不自动轮换，仅保留现有白名单（空白名单启动需已有组白名单快照）">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
          <el-form-item v-if="hedgeTimedSwapOn" label="定时换币间隔(h)" class="form-item-half">
            <div class="input-with-icon">
              <el-input-number
                v-model="config.grid.dynamic_whitelist_interval_hours"
                :min="1" :max="24" :step="1" :precision="0"
                controls-position="right" class="num-input"
              />
              <el-tooltip placement="top" effect="dark" content="定时换币开启时的扫描间隔（小时，1~24）">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 对冲单腿护栏 -->
        <div v-if="isScanner && isHedgeMode" class="form-row hedge-config__row">
          <el-form-item label="单腿浮亏止损(%)" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="hedgeLegFloatLossOn" />
              <el-input-number
                v-if="hedgeLegFloatLossOn"
                v-model="config.grid.hedge_leg_max_float_loss_ratio"
                :min="0.1" :step="1" :controls="false" class="num-input"
              />
              <el-tooltip placement="top" effect="dark" content="单腿浮亏达到该对腿预算的百分比时整笔止损；关闭时不生效">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <div v-if="isScanner && isHedgeMode" class="form-row hedge-config__row">
          <el-form-item label="逆势最长持有(h)" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="hedgeAdverseHoldOn" />
              <el-input-number
                v-if="hedgeAdverseHoldOn"
                v-model="config.grid.hedge_adverse_max_hold_hours"
                :min="1" :step="1" :controls="false" class="num-input"
              />
              <el-tooltip placement="top" effect="dark" content="逆势腿超过该时长未成交后，按最大浮亏释放一格减仓；关闭时不生效">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
          <el-form-item label="裸腿超时" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="hedgeNakedTimeoutOn" />
              <el-input-number
                v-if="hedgeNakedTimeoutOn"
                v-model="config.grid.hedge_naked_leg_max_minutes"
                :min="1" :step="10" :controls="false" class="num-input hedge-guard-input"
              />
              <el-tooltip placement="top" effect="dark" content="同一交易对只有单腿持仓超过该时长（分钟）时，平掉裸腿并换出该对；关闭时不生效；单币对冲止盈仅在双腿同时持仓时触发">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <div v-if="isScanner && isHedgeMode" class="form-row hedge-config__row">
          <el-form-item label="净敞口带" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="hedgeNetExposureOn" />
              <el-input-number
                v-if="hedgeNetExposureOn"
                v-model="config.grid.hedge_net_exposure_band"
                :min="0.01" :max="1" :step="0.1" :precision="2" :controls="false" class="num-input"
              />
              <el-tooltip placement="top" effect="dark" content="单对 |多-空|/max(多,空) 超过该带时禁止超重侧继续加仓；单腿状态敞口=1 会禁止该腿加仓；关闭时不生效">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 行4（所有模式）：区间追踪 -->
        <div class="form-row">
          <el-form-item label="向上追踪" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.trailing_up" />
              <el-tooltip placement="top" effect="dark" content="当前周期收盘价涨破网格上沿后，每根 K 线向上平移一格，直到区间重新包住价格">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>

          <el-form-item label="向下追踪" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.trailing_down" />
              <el-tooltip placement="top" effect="dark" content="当前周期收盘价跌破网格下沿后，每根 K 线向下平移一格，直到区间重新包住价格">
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 行6（所有模式）：动态金额（本机锚点）+ 趋势过滤的提示锚 -->
        <div class="form-row">
          <el-form-item label="动态每格金额" class="form-item-half">
            <div class="input-with-icon">
              <el-switch v-model="config.grid.dynamic_amount_enable" />
              <el-tooltip placement="top" effect="dark">
                <template #content>
                  开启后每格按本机器人自身资金等比缩放：每格 = (初始资金 + 本机累计盈亏) ÷ (网格数 × 最大持仓数)<br/>
                  只统计本机盈亏（已实现 + 浮动），其他机器人盈亏不影响本机；仅对新建仓/加仓格生效，已开格位不回溯调整；关闭时用保存时静态每格金额
                </template>
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>

        <!-- 行5（所有模式）：趋势过滤与 EMA 结构过滤完全耦合，只保留一个前端开关 -->
        <div class="form-row">
          <el-form-item label="趋势过滤" class="form-item-full">
            <div class="input-with-icon">
              <el-switch v-model="trendFilterOn" />
              <el-tooltip placement="top" effect="dark">
                <template #content>
                  打开后同时启用动量过滤与 EMA 结构过滤：仅限制触发币种的加仓，减仓止盈不受影响。<br/>
                  动量层：做空遇暴涨/做多遇暴跌暂停，含 24h 动量 + 快窗口（4h/12h）<br/>
                  + 慢窗口（5日/7日），复位阈值均为暂停值一半<br/>
                  结构层：4h EMA20/50/100 + 日线 EMA20/50 排列逆向时阻断，<br/>
                  收盘价收复 EMA 中轨±0.5×ATR 连续确认后解除；回测需约 90 天数据预热
                </template>
                <el-icon class="section-label__info"><InfoFilled /></el-icon>
              </el-tooltip>
            </div>
          </el-form-item>
        </div>
      </div>

      <!-- ── 7. 网格预览（可折叠） ── -->
      <div v-if="gridPreview" class="grid-preview-wrapper">
        <div class="grid-preview-header" @click="showGridPreview = !showGridPreview">
          <div class="grid-preview-title">
            <span>网格预览</span>

            <!-- 原有的统计数据 -->
            <span class="grid-preview-stats-inline">
              单格价值 ≈ {{ (perGrid * leverage).toFixed(2) }} USDT |
              格距 ≈ {{ gridPreview.stepText }} |
              每格利润 ≈ {{ gridPreview.profitText }} |
              总投入 ≈ {{ gridPreview.totalText }} USDT |
              最大持仓 {{ config.grid.max_open_grids }} 格
            </span>

            <!-- ★ 新增：止盈低于手续费的红色警告 -->
            <span v-if="isProfitTooLow" class="grid-preview-warn" style="color: var(--el-color-danger);">
              <el-icon><WarningFilled /></el-icon>
              单格利润过低，可能无法覆盖手续费，建议增加网格步长或减少网格数
            </span>

            <!-- 原有的格距过小提示 -->
            <span v-if="gridPreview.tooNarrow && !isProfitTooLow" class="grid-preview-warn">
              <el-icon><WarningFilled /></el-icon> 格距过小
            </span>
          </div>
          <el-icon class="toggle-icon" :class="{ 'is-expanded': showGridPreview }">
            <ArrowDown />
          </el-icon>
        </div>

        <el-collapse-transition>
          <div v-show="showGridPreview" class="grid-preview-content">
            <div class="grid-preview-divider">
              <span class="divider-line"></span>
              <span class="divider-text">当前价 {{ gridPreview.refPriceText }}</span>
              <span class="divider-line"></span>
            </div>

            <div class="grid-preview-section">
              <div class="grid-preview-section-title">{{ gridPreview.topLabel }}</div>
              <div class="grid-preview__lines">
                <span v-for="(p, i) in gridPreview.topLevels" :key="'top-'+i">
                  {{ p }}
                </span>
              </div>
            </div>

            <div class="grid-preview-section">
              <div class="grid-preview-section-title">{{ gridPreview.bottomLabel }}</div>
              <div class="grid-preview__lines">
                <span v-for="(p, i) in gridPreview.bottomLevels" :key="'bot-'+i">
                  {{ p }}
                </span>
              </div>
            </div>
          </div>
        </el-collapse-transition>
      </div>

    </el-form>
  </div>
</template>

<script setup>
// ... 保持原样，逻辑未变
import { computed, ref, onMounted, onBeforeUnmount, watch } from 'vue'
import axios from 'axios'
import { ElMessage } from 'element-plus'
import { InfoFilled, WarningFilled, ArrowDown } from '@element-plus/icons-vue'
import { gridReduceDistance } from '@/config/gridMath.js'

const API = ''
const FEE_RATE = 0.001 // 双边预计手续费 0.1% (Taker)

const props = defineProps({
  config: { type: Object, required: true },
  capital: { type: Number, default: 1000 },
  pair:    { type: String, default: '' },
  direction: { type: String, default: 'long' },
  leverage:  { type: Number, default: 1 },
  isScanner: { type: Boolean, default: false },
  hedgeMode: { type: Boolean, default: false },
  botId: { type: [Number, String], default: null },
  maxOpenTrades: { type: Number, default: 1 },
})

const isHedgeMode = computed(() => props.hedgeMode)

// 对冲定时换币：以 dynamic_whitelist_interval_hours > 0 表示开启，0 表示关闭
const lastHedgeTimedSwapHours = ref(2)
const hedgeTimedSwapOn = computed({
  get() {
    return Number(props.config?.grid?.dynamic_whitelist_interval_hours) > 0
  },
  set(v) {
    const g = props.config?.grid
    if (!g) return
    const cur = Number(g.dynamic_whitelist_interval_hours)
    if (v) {
      g.dynamic_whitelist_interval_hours = cur > 0
        ? cur
        : (lastHedgeTimedSwapHours.value > 0 ? lastHedgeTimedSwapHours.value : 2)
    } else {
      if (cur > 0) lastHedgeTimedSwapHours.value = cur
      g.dynamic_whitelist_interval_hours = 0
    }
  },
})

// 对冲数值护栏：0 = 关闭；开关开启时恢复上次正值或默认值
const HEDGE_GUARD_DEFAULTS = {
  hedge_leg_max_float_loss_ratio: 15,
  hedge_leg_max_margin_ratio: 60,
  hedge_adverse_max_hold_hours: 48,
  hedge_naked_leg_max_minutes: 120,
  hedge_net_exposure_band: 0.5,
}
const hedgeGuardLast = ref({ ...HEDGE_GUARD_DEFAULTS })
const makeHedgeGuardToggle = (key) => computed({
  get() {
    return Number(props.config?.grid?.[key]) > 0
  },
  set(v) {
    const g = props.config?.grid
    if (!g) return
    const cur = Number(g[key])
    if (v) {
      const last = Number(hedgeGuardLast.value[key])
      const def = Number(HEDGE_GUARD_DEFAULTS[key])
      g[key] = cur > 0 ? cur : (last > 0 ? last : def)
    } else {
      if (cur > 0) hedgeGuardLast.value[key] = cur
      g[key] = 0
    }
  },
})
const hedgeLegFloatLossOn = makeHedgeGuardToggle('hedge_leg_max_float_loss_ratio')
const hedgeLegMaxMarginOn = makeHedgeGuardToggle('hedge_leg_max_margin_ratio')
const hedgeAdverseHoldOn = makeHedgeGuardToggle('hedge_adverse_max_hold_hours')
const hedgeNakedTimeoutOn = makeHedgeGuardToggle('hedge_naked_leg_max_minutes')
const hedgeNetExposureOn = makeHedgeGuardToggle('hedge_net_exposure_band')

// 趋势过滤（完全耦合）：前端只有一个按钮，后端以 enabled 为总开关。
// 打开时同步启用动量层（fast/slow 窗口）与 EMA 结构层（4h ema_enable + 日线 daily_enable）；
// 关闭时全部子开关同步复位。旧配置任一子层开启即视为总开关开启（与后端 normalize_trend_filter 同口径）。
const TREND_FILTER_KEYS = ['enabled', 'fast_window_enable', 'slow_window_enable', 'ema_enable', 'daily_enable']
const trendFilterOn = computed({
  get() {
    const tf = props.config?.grid?.trend_filter
    if (!tf) return false
    return TREND_FILTER_KEYS.some((key) => !!tf[key])
  },
  set(v) {
    const tf = props.config?.grid?.trend_filter
    if (!tf) return
    for (const key of TREND_FILTER_KEYS) tf[key] = !!v
  },
})

// 弹性仓位：UI 以「天」展示，内部存储为「小时」
const elasticIdleDays = computed({
  get() {
    const v = Number(props.config?.grid?.elastic_slots?.zombie_idle_hours)
    return Number.isFinite(v) && v > 0 ? Math.round(v / 24) : 7
  },
  set(v) {
    const target = props.config?.grid?.elastic_slots
    if (!target) return
    const days = Number(v)
    target.zombie_idle_hours = Number.isFinite(days) && days > 0 ? Math.round(days * 24) : 24
  },
})

const emit = defineEmits(['timeframe-change', 'min-capital-change'])

// 确保趋势过滤配置对象存在（使用 watch 监听并初始化）
watch(
  () => props.config?.grid,
  (grid) => {
    if (grid && !grid.trend_filter) {
      grid.trend_filter = {
        enabled: false,
      }
    }
    // EMA 结构过滤子参数兜底（旧配置可能缺失）
    if (grid?.trend_filter) {
      const tf = grid.trend_filter
      if (tf.ema_enable === undefined) tf.ema_enable = false
      if (tf.ema_fast === undefined) tf.ema_fast = 20
      if (tf.ema_mid === undefined) tf.ema_mid = 50
      if (tf.ema_slow === undefined) tf.ema_slow = 100
      if (tf.ema_enter_bars === undefined) tf.ema_enter_bars = 2
      if (tf.ema_exit_bars === undefined) tf.ema_exit_bars = 2
      if (tf.ema_exit_atr_buffer === undefined) tf.ema_exit_atr_buffer = 0.5
      if (tf.ema_max_block_hours === undefined) tf.ema_max_block_hours = 72
      if (tf.fast_window_enable === undefined) tf.fast_window_enable = false
      if (tf.fast_bar_pct === undefined) tf.fast_bar_pct = 6.0
      if (tf.fast_3b_pct === undefined) tf.fast_3b_pct = 12.0
      if (tf.slow_window_enable === undefined) tf.slow_window_enable = false
      if (tf.slow_30b_pct === undefined) tf.slow_30b_pct = 12.0
      if (tf.slow_42b_pct === undefined) tf.slow_42b_pct = 15.0
      if (tf.daily_enable === undefined) tf.daily_enable = false
      if (tf.daily_ema_fast === undefined) tf.daily_ema_fast = 20
      if (tf.daily_ema_mid === undefined) tf.daily_ema_mid = 50
      if (tf.daily_enter_bars === undefined) tf.daily_enter_bars = 2
      if (tf.daily_exit_bars === undefined) tf.daily_exit_bars = 2
      if (tf.daily_exit_atr_buffer === undefined) tf.daily_exit_atr_buffer = 0.5
      if (tf.daily_max_block_hours === undefined) tf.daily_max_block_hours = 0
    }
    // 初始化自适应区间默认值
    if (grid && grid.adaptive_range_enable) {
      if (grid.adaptive_range_min_pct === undefined) grid.adaptive_range_min_pct = 0.02
      if (grid.adaptive_range_max_pct === undefined) grid.adaptive_range_max_pct = 0.30
      if (grid.adaptive_range_multiplier === undefined) grid.adaptive_range_multiplier = 1.0
      if (grid.adaptive_range_smooth === undefined) grid.adaptive_range_smooth = true
      if (grid.adaptive_range_smooth_factor === undefined) grid.adaptive_range_smooth_factor = 0.7
    }
    // ★ 超时释放一格兜底（旧配置可能缺失 time_stop 子对象）
    if (grid) {
      if (!grid.time_stop || typeof grid.time_stop !== 'object') {
        grid.time_stop = { enable: false, timeout_hours: 168, slot_rule: 'oldest' }
      } else {
        const ts = grid.time_stop
        if (ts.enable === undefined) ts.enable = false
        if (!(Number(ts.timeout_hours) > 0)) ts.timeout_hours = 168
        if (!['max_loss', 'oldest'].includes(ts.slot_rule)) ts.slot_rule = 'oldest'
      }
    }
    // ★ 弹性仓位兜底（旧配置可能缺失 elastic_slots 子对象）
    if (grid) {
      if (!grid.elastic_slots || typeof grid.elastic_slots !== 'object') {
        grid.elastic_slots = {
          enable: false,
          max_expand: 2,
          zombie_idle_hours: 168,
        }
      } else {
        const es = grid.elastic_slots
        if (es.enable === undefined) es.enable = false
        if (!(Number(es.max_expand) > 0)) es.max_expand = 2
        if (!(Number(es.zombie_idle_hours) > 0)) es.zombie_idle_hours = 168
      }
      // 信号驱动换币兜底（旧配置缺失时补默认，与后端 defaults.py 一致：默认关闭）
      if (grid.signal_driven_entry_enable === undefined) grid.signal_driven_entry_enable = false
      if (grid.signal_candidate_pool_mult == null) grid.signal_candidate_pool_mult = 3
      if (grid.signal_min_score == null) grid.signal_min_score = 60
      if (grid.signal_score_ttl_hours == null) grid.signal_score_ttl_hours = 6
      if (grid.signal_fresh_bars == null) grid.signal_fresh_bars = 2
      if (grid.signal_max_drift_steps == null) grid.signal_max_drift_steps = 0.5
      if (grid.signal_pair_cooldown_hours == null) grid.signal_pair_cooldown_hours = 2
      if (grid.signal_close_pick_fresh_first === undefined) grid.signal_close_pick_fresh_first = true
    }
  },
  { immediate: true, deep: true }
)

// 多因子/对冲模式不支持「触发价启动」（单一绝对价无法适配多币种），
// 兼容旧配置：若值仍为 trigger，自动回退为网格触发
watch(
  () => [props.isScanner, props.config?.grid?.start_mode],
  ([scanner, mode]) => {
    if (scanner && mode === 'trigger' && props.config?.grid) {
      props.config.grid.start_mode = 'grid'
    }
  },
  { immediate: true }
)
const minNotionalFromApi = ref(10)
let pairLimitsRequestId = 0
const onTimeframeChange = (val) => {
  emit('timeframe-change', val)
}
let pairLimitsTimer = null
const loadingSuggest = ref(0)
const lastSuggestInfo = ref('')
const currentPrice = ref(null)
// ★ tick 精度对应的价格小数位（null = 未知）
const pricePrecision = ref(null)
const priceInputPrecision = computed(() =>
  Number.isInteger(pricePrecision.value) ? pricePrecision.value : undefined
)

const loadPricePrecision = async () => {
  pricePrecision.value = null
  if (!props.botId || !props.pair) return
  try {
    const { data } = await axios.get(`${API}/chart/pair-precision/${props.botId}`, {
      params: { pair: props.pair, side: props.direction },
    })
    const d = data?.decimals
    pricePrecision.value = (d === null || d === undefined) ? null : Number(d)
  } catch (e) {
    pricePrecision.value = null
  }
}
const showGridPreview = ref(false)
const PRICE_REFRESH_INTERVAL = 30000
let priceRefreshTimer = null
let priceRequestId = 0
const previewLower = ref(0)
const previewUpper = ref(0)
const runtimeGrid = ref({ active: false })
const manualPreviewOverride = ref(false)
const runtimeSyncReady = ref(false)
let runtimeGridTimer = null

const perGrid = computed(() => {
  const c = props.config?.grid || {}
  const count = Math.max(1, Number(c.grid_count || 0))
  const cap = Number(props.capital || 0)
  // 与策略 _grid_pair_allocated_capital 一致：显式单格金额优先
  // 动态金额开启时预览也显示「当前资金」下的每格，并标注「（动态）」
  const amountPerGrid = Number(c.amount_per_grid || 0)
  if (Number.isFinite(amountPerGrid) && amountPerGrid > 0) return amountPerGrid
  if (c.dynamic_amount_enable) {
    const maxOpen = Math.max(1, Number(props.maxOpenTrades || 1))
    return cap / (count * maxOpen)
  }
  return cap / count
})

// 全部持仓占用率自动值 = 单交易对占用率 × 最大持仓数（并发持仓/交易对数）
const totalMarginAutoRatio = computed(() => {
  const g = props.config?.grid || {}
  const pairRatio = Number(g.pair_margin_ratio ?? 10)
  const maxPos = Math.max(1, Number(props.maxOpenTrades || g.max_open_grids || g.grid_count || 1))
  return pairRatio * maxPos
})

// 用户手动修改全部持仓占用率后置位，之后不再被自动值覆盖（值随配置持久化）
const onTotalRatioManual = () => {
  const g = props.config?.grid
  if (g) g.total_margin_ratio_manual = true
}

// 启用时自动调整为「单交易对占用率 × 最大持仓数」；未启用恢复默认 50；
// 用户手动输入过（total_margin_ratio_manual）则保持用户值
watch(
  () => props.config?.grid?.total_margin_limit_enable,
  (val) => {
    const g = props.config?.grid
    if (!g) return
    if (val && !g.total_margin_ratio_manual) {
      g.total_margin_ratio = totalMarginAutoRatio.value
    } else if (!val && !g.total_margin_ratio_manual) {
      g.total_margin_ratio = 50
    }
  },
  { immediate: true }
)

// 弹性仓位仅支持多因子模式；切到手动/对冲时强制关闭，避免带入不可见配置
watch(
  () => [props.isScanner, isHedgeMode.value],
  ([scanner, hedge]) => {
    const g = props.config?.grid
    if (g?.elastic_slots && (!scanner || hedge) && g.elastic_slots.enable) {
      g.elastic_slots.enable = false
    }
  },
  { immediate: true }
)

// 自动模式下，单交易对占用率或最大持仓数变化时联动更新
watch(
  () => [
    props.config?.grid?.pair_margin_ratio,
    props.maxOpenTrades,
    props.config?.grid?.total_margin_ratio_manual,
  ],
  () => {
    const g = props.config?.grid
    if (g?.total_margin_limit_enable && !g.total_margin_ratio_manual) {
      g.total_margin_ratio = totalMarginAutoRatio.value
    }
  }
)

const triggerPriceTip = computed(() => {
  const g = props.config?.grid
  if (!g || g.start_mode !== 'trigger') return ''

  const trigger = Number(g.trigger_price || 0)
  const current = Number(currentPrice.value || 0)

  if (trigger <= 0) return '请输入触发价格'
  if (current <= 0) return ''

  const isShort = props.direction === 'short'

  if (!isShort) {
    if (trigger > current) {
      return `做多时，触发价通常应低于当前价 (${current})，以便在下跌时接盘`
    } else {
      return `价格跌至 ${trigger} 时，将买入首仓`
    }
  } else {
    if (trigger < current) {
      return `做空时，触发价通常应高于当前价 (${current})，以便在上涨时做空`
    } else {
      return `价格涨至 ${trigger} 时，将卖出首仓`
    }
  }
})

const triggerPriceError = computed(() => {
  const tip = triggerPriceTip.value
  return tip.startsWith('做多时') || tip.startsWith('做空时')
})

const onGridCountChange = (val) => {
  const c = props.config?.grid
  if (!c) return
  const n = Math.max(1, Number(val || 0))
  const prev = Number(c.max_open_grids || 0)

  if (prev <= 0) {
    c.max_open_grids = n
  } else if (prev > n) {
    c.max_open_grids = n
  }
}

const applySuggest = async (days) => {
  if (!props.pair) {
    ElMessage.warning('请先选择交易对')
    return
  }
  loadingSuggest.value = days
  try {
    const { data } = await axios.get(`${API}/chart/grid/suggest`, {
      params: { pair: props.pair, days }
    })

    if (!data || data.error) {
      ElMessage.warning('无法获取历史数据，请手动输入区间')
      return
    }

    props.config.grid.lower_price = data.lower_price
    props.config.grid.upper_price = data.upper_price
    resetTrailingPreview()

    if (!props.config.grid.grid_count || props.config.grid.grid_count <= 0) {
      props.config.grid.grid_count = data.suggest_grid_count || 20
    }
    if (!props.config.grid.max_open_grids || props.config.grid.max_open_grids <= 0) {
      props.config.grid.max_open_grids = props.config.grid.grid_count
    }

    currentPrice.value = data.current_price
    lastSuggestInfo.value = `当前价 ${data.current_price} | 近 ${days} 天 [${data.raw_low}, ${data.raw_high}]`

    if (Number(props.config.grid.max_open_grids) > Number(props.config.grid.grid_count)) {
      props.config.grid.max_open_grids = props.config.grid.grid_count
    }
    ElMessage.success(`已根据近 ${days} 天极值填入区间`)
  } catch (e) {
    console.error('[applySuggest] failed', e)
    ElMessage.error('获取建议区间失败')
  } finally {
    loadingSuggest.value = 0
  }
}

watch(() => props.pair, (newPair) => {
  if (!newPair) return
  if (pairLimitsTimer) clearTimeout(pairLimitsTimer)
  pairLimitsTimer = setTimeout(async () => {
    const requestId = ++pairLimitsRequestId
    minNotionalFromApi.value = 10
    try {
      const { data } = await axios.get(`${API}/exchange/pair_limits`, {
        params: { pair: newPair }
      })
      const minNotional = Number(data?.min_notional)
      if (requestId === pairLimitsRequestId && Number.isFinite(minNotional) && minNotional > 0) {
        minNotionalFromApi.value = minNotional
        if (props.config?.grid) {
          props.config.grid.min_notional_value = minNotional
        }
      }
    } catch (e) {
      if (requestId !== pairLimitsRequestId) return
      minNotionalFromApi.value = 10
    }
  }, 300)
}, { immediate: true })

const minGridCapital = computed(() => {
  const c = props.config?.grid || {}
  const count = Math.max(1, Number(c.grid_count || 20))
  const leverage = Number(props.leverage || 1)
  const minNotional = minNotionalFromApi.value

  // 每格最低保证金 = 最小名义价值 / 杠杆
  const minPerGrid = minNotional / leverage
  // 单币总资金需求 = 每格最低保证金 * 网格数量
  return minPerGrid * count
})

watch(minGridCapital, (val) => {
  emit('min-capital-change', val)
}, { immediate: true })

const initDefaultRange = async () => {
  const g = props.config?.grid || {}
  if (props.isScanner) return;
  // 如果没有交易对，直接中断，不发请求！
  if (!props.pair) return;

  try {
    const { data } = await axios.get(`${API}/chart/candles`, {
      params: { pair: props.pair, timeframe: props.config?.timeframe || '5m' }
    })
    if (!Array.isArray(data) || !data.length) return
    const price = Number(data[data.length - 1].close)
    if (!Number.isFinite(price) || price <= 0) return

    props.config.grid.lower_price = +(price * 0.9).toFixed(4)
    props.config.grid.upper_price = +(price * 1.1).toFixed(4)
    resetTrailingPreview()

    if (props.config.grid.start_mode === 'trigger' &&
        (!props.config.grid.trigger_price || props.config.grid.trigger_price <= 0)) {
      const isShort = props.direction === 'short'
      if (isShort) {
        props.config.grid.trigger_price = +(price * 1.02).toFixed(4)
      } else {
        props.config.grid.trigger_price = +(price * 0.98).toFixed(4)
      }
    }
    if (!props.config.grid.grid_count || props.config.grid.grid_count <= 0) {
      props.config.grid.grid_count = 20
    }
    if (!props.config.grid.max_open_grids || props.config.grid.max_open_grids <= 0) {
      props.config.grid.max_open_grids = props.config.grid.grid_count
    }
    currentPrice.value = price
    lastSuggestInfo.value = `默认区间 ±10%（当前价 ${price}）`
  } catch (e) {
    console.warn('[initDefaultRange] failed', e)
  }
}

const refreshCurrentPrice = async () => {
  if (!props.pair) {
    currentPrice.value = null
    return
  }

  const requestId = ++priceRequestId
  try {
    const { data } = await axios.get(`${API}/chart/price`, {
      params: { pair: props.pair }
    })
    const price = Number(data?.price)
    if (requestId === priceRequestId && Number.isFinite(price) && price > 0) {
      currentPrice.value = price
    }
  } catch (e) {
    if (requestId === priceRequestId) {
      console.warn('[refreshCurrentPrice] failed', e)
    }
  }
}

const resetTrailingPreview = () => {
  const g = props.config?.grid || {}
  previewLower.value = Number(g.lower_price || 0)
  previewUpper.value = Number(g.upper_price || 0)
}

const applyManualGridPreview = () => {
  // 如果还没准备好，或者没有挂载 botId，直接重置
  if (!runtimeSyncReady.value || !props.botId) {
    resetTrailingPreview()
    return
  }

  // 只要用户手动修改了价格，就覆盖后端的追踪预览，以用户的输入为准
  manualPreviewOverride.value = true
  runtimeGrid.value = { active: false }
  resetTrailingPreview()
}

const refreshRuntimeGrid = async () => {
  // ★ 修复 1：如果 botId 是无效的（比如 undefined, null, 空字符串, 或是字符串 'undefined'）
  if (
    !props.botId ||
    props.botId === 'undefined' ||
    props.botId === 'null' ||
    props.botId === 0 ||
    String(props.botId).trim() === ''
  ) {
    runtimeGrid.value = { active: false }
    resetTrailingPreview()
    return
  }

  try {
    const side = props.direction === 'short' ? 'short' : 'long'
    const { data } = await axios.get(`${API}/bots/${props.botId}/grid-runtime`, { params: { side } })

    if (data?.active) {
      runtimeGrid.value = data
      previewLower.value = Number(data.lower || 0)
      previewUpper.value = Number(data.upper || 0)
      manualPreviewOverride.value = false
    } else {
      runtimeGrid.value = { active: false }
      if (manualPreviewOverride.value) {
        resetTrailingPreview()
      }
    }
  } catch (e) {
    // ★ 修复 3：静默拦截 404，不打印任何 console.warn
    if (e?.response?.status === 404) {
      runtimeGrid.value = { active: false }
      return
    }

    // 只有其他非 404 错误（比如断网、500）才打印警告
    console.warn('[refreshRuntimeGrid] failed', e)
  }
}

watch(() => props.pair, async (newPair) => {
  priceRequestId += 1
  currentPrice.value = null
  runtimeGrid.value = { active: false }
  if (newPair) await refreshCurrentPrice()
}, { immediate: true })

watch(
  () => [
    props.config?.grid?.lower_price,
    props.config?.grid?.upper_price,
    props.config?.grid?.grid_count,
    props.config?.grid?.spacing_algo,
  ],
  applyManualGridPreview,
  { immediate: true },
)

// ==========================================
// 互斥逻辑：止损 vs 追踪
// ==========================================

// 1. 开启/关闭 向上追踪 时，联动上沿止损
watch(() => props.config.grid.trailing_up, (val) => {
  if (val && props.config.grid.stop_above_upper) {
    ElMessage.warning('开启向上追踪后，突破上沿止损已自动关闭')
    props.config.grid.stop_above_upper = false
  }
})

// 2. 开启/关闭 突破上沿止损 时，联动向上追踪
watch(() => props.config.grid.stop_above_upper, (val) => {
  if (val && props.config.grid.trailing_up) {
    ElMessage.warning('开启突破上沿止损后，向上追踪已自动关闭')
    props.config.grid.trailing_up = false
  }
})

// 3. 开启/关闭 向下追踪 时，联动下沿止损
watch(() => props.config.grid.trailing_down, (val) => {
  if (val && props.config.grid.stop_below_lower) {
    ElMessage.warning('开启向下追踪后，跌破下沿止损已自动关闭')
    props.config.grid.stop_below_lower = false
  }
})

// 4. 开启/关闭 跌破下沿止损 时，联动向下追踪
watch(() => props.config.grid.stop_below_lower, (val) => {
  if (val && props.config.grid.trailing_down) {
    ElMessage.warning('开启跌破下沿止损后，向下追踪已自动关闭')
    props.config.grid.trailing_down = false
  }
})

onMounted(async () => {
  loadPricePrecision()
  await initDefaultRange()
  await refreshCurrentPrice()
  await refreshRuntimeGrid()
  runtimeSyncReady.value = true
  priceRefreshTimer = setInterval(refreshCurrentPrice, PRICE_REFRESH_INTERVAL)
  runtimeGridTimer = setInterval(refreshRuntimeGrid, PRICE_REFRESH_INTERVAL)
})

// 交易对/机器人/方向变化时重新拉取 tick 精度
watch([() => props.pair, () => props.botId, () => props.direction], loadPricePrecision)

onBeforeUnmount(() => {
  if (priceRefreshTimer) {
    clearInterval(priceRefreshTimer)
    priceRefreshTimer = null
  }
  if (runtimeGridTimer) {
    clearInterval(runtimeGridTimer)
    runtimeGridTimer = null
  }
  priceRequestId += 1
})

// 在 GridPanel.vue 的 gridPreview 计算属性开头，加入前端模拟追踪逻辑：
const gridPreview = computed(() => {
  const c = props.config?.grid || {}

  // 1. 获取当前实际基准区间
  let currentLower = Number(previewLower.value || c.lower_price || 0)
  let currentUpper = Number(previewUpper.value || c.upper_price || 0)
  const count = Number(c.grid_count || 0)

  if (currentLower <= 0 || currentUpper <= 0 || count <= 0 || currentUpper <= currentLower) return null
  const refPrice = currentPrice.value || (currentLower + currentUpper) / 2
  // ================= ★ 新增：前端模拟动态追踪 =================
  // 如果开启了追踪，且当前价超出了区间，前端预览自动计算平移
  const step = (currentUpper - currentLower) / count

  if (step > 0) {
    if (c.trailing_down && refPrice < currentLower - step * 0.5) {
      const shiftCount = Math.floor((currentLower - refPrice) / step) + 1
      const shiftDistance = shiftCount * step
      currentLower -= shiftDistance
      currentUpper -= shiftDistance
    } else if (c.trailing_up && refPrice > currentUpper + step * 0.5) {
      const shiftCount = Math.floor((refPrice - currentUpper) / step) + 1
      const shiftDistance = shiftCount * step
      currentLower += shiftDistance
      currentUpper += shiftDistance
    }
  }
  const runtimeLevels = runtimeGrid.value.active && Array.isArray(runtimeGrid.value.levels)
    ? runtimeGrid.value.levels.map(Number).filter(Number.isFinite)
    : []
  const levels = runtimeLevels.length >= 2 ? runtimeLevels : []
  if (levels.length === 0 && c.spacing_algo === 'geometric') {
    const ratio = Math.pow(currentUpper / currentLower, 1 / count)
    for (let i = 0; i <= count; i++) levels.push(currentLower * Math.pow(ratio, i))
  } else if (levels.length === 0) {
    const stepSize = (currentUpper - currentLower) / count
    for (let i = 0; i <= count; i++) levels.push(currentLower + stepSize * i)
  }

  // ★ 价格类文本按 tick 精度小数位渲染，未知时回退 4 位
  const pd = Number.isInteger(pricePrecision.value) ? pricePrecision.value : 4
  const step0 = levels[1] - levels[0]
  const stepPct = (step0 / levels[0]) * 100
  const stepText = `${step0.toFixed(pd)} (${stepPct.toFixed(2)}%)`

  // ★ 止盈口径与策略/后端完全一致：
  //   classic 模式强制用网格步长；scalping/follow 用 tp_per_grid_pct。
  const mode = String(
    c.grid_mode || (Number(c.tp_per_grid_pct || 0) > 0 ? 'scalping' : 'classic')
  ).toLowerCase()
  const effectiveTpPct = mode === 'classic'
    ? 0
    : (Number(c.tp_per_grid_pct || 0) > 0 ? c.tp_per_grid_pct : 0.5)
  const profitMinPct = levels[1] > 0
    ? (gridReduceDistance(levels[1], step0, effectiveTpPct) / levels[1]) * 100
    : 0
  const profitMaxPct = levels[0] > 0
    ? (gridReduceDistance(levels[0], step0, effectiveTpPct) / levels[0]) * 100
    : 0

  // 假设杠杆（从外部传入或默认，这里为了让组件独立，通过 props 获取，如果没有就用 1）
  const leverage = Number(props.leverage || 1)
  // 每格毛利（含杠杆）
  const profitUsdt = perGrid.value * leverage * (profitMinPct / 100)
  const profitText = `${profitUsdt.toFixed(2)} USDT (${profitMinPct.toFixed(2)}% ~ ${profitMaxPct.toFixed(2)}%)`

  const tooNarrow = stepPct < 0.2
  const total = (perGrid.value * count).toFixed(2)

  // 计算当前手续费成本
  const feeCost = perGrid.value * leverage * FEE_RATE

  let splitIdx = levels.findIndex(lv => lv >= refPrice)
  if (splitIdx === -1) splitIdx = count

  const formatLv = (lv) => lv.toFixed(pd)

  let topLevels = []
  let bottomLevels = []
  let topLabel = ''
  let bottomLabel = ''

  // 界面永远展示满 35 个格子：
  if (props.direction === 'long') {
    topLevels = levels.slice(splitIdx).map(formatLv).reverse()
    bottomLevels = levels.slice(0, splitIdx).map(formatLv).reverse()
    topLabel = '🟢 减仓网格'
    bottomLabel = '🔴 加仓网格'
  } else {
    topLevels = levels.slice(splitIdx).map(formatLv).reverse()
    bottomLevels = levels.slice(0, splitIdx).map(formatLv).reverse()
    topLabel = '🔴 加仓网格'
    bottomLabel = '🟢 减仓网格'
  }
  // ★ 多因子模式下没有固定价格，显示提示
  if (props.isScanner && (Number(c.lower_price) <= 0 || Number(c.upper_price) <= 0)) {
    return {
      stepText: '等待实盘启动',
      profitText: '等待实盘启动',
      totalText: (perGrid.value * (c.grid_count || 20)).toFixed(2),
      topLevels: [],
      bottomLevels: [],
      topLabel: '🟢 减仓网格 (启动后自动计算)',
      bottomLabel: '🔴 加仓网格 (启动后自动计算)',
      refPriceText: '未知',
      tooNarrow: false,
      profitUsdt: 0,
      feeCost: 0,
    }
  }

  return {
    stepText,
    profitText,
    totalText: total,
    topLevels,
    bottomLevels,
    topLabel,
    bottomLabel,
    refPriceText: refPrice.toFixed(pd),
    tooNarrow,
    profitUsdt, // 返回毛利润
    feeCost,    // 返回手续费
  }
})

// ==========================================
// 网格成交模式：
//   classic  经典网格：止盈=网格步长，减仓后按成交价回补
//   scalping 高频剥头皮：止盈=建仓价百分比，减仓后按成交价回补
//   follow   持仓跟随：止盈=建仓价百分比，减仓后加仓锚点跟随下一剩余格
// 只使用 grid_mode + tp_per_grid_pct，避免额外布尔开关与生效值冲突。
// ==========================================
const GRID_MODES = ['classic', 'scalping', 'follow']
const DEFAULT_SCALPING_TP_PCT = 0.5
const lastScalpPct = ref(DEFAULT_SCALPING_TP_PCT)

const gridMode = computed({
  get: () => {
    const g = props.config?.grid
    const mode = String(g?.grid_mode || '').toLowerCase()
    if (GRID_MODES.includes(mode)) return mode
    // 兼容旧配置：没有 grid_mode 时按 tp_per_grid_pct 推导
    return Number(g?.tp_per_grid_pct || 0) > 0 ? 'scalping' : 'classic'
  },
  set: (mode) => {
    const g = props.config?.grid
    if (!g || !GRID_MODES.includes(mode)) return
    if (mode === 'classic') {
      const current = Number(g.tp_per_grid_pct || 0)
      if (current > 0) lastScalpPct.value = current
      g.tp_per_grid_pct = 0
    } else {
      const current = Number(g.tp_per_grid_pct || 0)
      const remembered = Number(lastScalpPct.value || 0)
      g.tp_per_grid_pct = current > 0
        ? current
        : (remembered > 0 ? remembered : DEFAULT_SCALPING_TP_PCT)
    }
    g.grid_mode = mode
  },
})

watch(
  () => props.config?.grid?.tp_per_grid_pct,
  (value) => {
    const pct = Number(value || 0)
    if (pct > 0) lastScalpPct.value = pct
  },
  { immediate: true }
)

const classicDynamicStepWarning = computed(
  () => gridMode.value === 'classic' && !!props.config?.grid?.dynamic_step_enable
)

const gridModeHintClass = computed(
  () => classicDynamicStepWarning.value ? 'is-warning' : 'is-info'
)

const gridModeHint = computed(() => {
  const g = props.config?.grid
  if (!g) return ''
  if (gridMode.value === 'classic') {
    if (g.dynamic_step_enable) {
      return '经典网格 + 动态加仓步长：加仓间距会随加仓次数放大，减仓仍按网格步长，二者不再一致。'
    }
    return '经典网格：止盈 = 网格步长；减仓成交后按成交价回补（接近交易所固定网格）。'
  }
  const pct = Number(g.tp_per_grid_pct || 0)
  const stepText = gridPreview.value?.stepText || ''
  if (gridMode.value === 'follow') {
    return `持仓跟随：止盈 = 建仓价 × ${pct}%${stepText ? `；当前格距约 ${stepText}` : ''}。减仓后加仓锚点跟随下一剩余格，跳空时回退为成交价。`
  }
  return `高频剥头皮：止盈 = 建仓价 × ${pct}%${stepText ? `；当前格距约 ${stepText}` : ''}。减仓后按成交价回补。`
})

// 计算是否利润过薄，无法覆盖手续费
const isProfitTooLow = computed(() => {
  if (!gridPreview.value) return false
  const feeCost = gridPreview.value.feeCost
  const worstProfit = gridPreview.value.profitUsdt // 直接用预览算出来的每格毛利

  // 如果利润 <= 预估手续费，则提示
  return worstProfit <= feeCost
})

// 手动模式（非多因子筛选）不支持单币止盈：隐藏开关并强制关闭，
// 避免与机器人风控止盈重复触发；同时手动模式单币运行，不需要全部持仓占用率
watch(
  () => props.isScanner,
  (scanner) => {
    if (!scanner && props.config?.grid) {
      props.config.grid.pair_tp_enabled = false
      props.config.grid.total_margin_limit_enable = false
    }
  },
  { immediate: true }
)

// 对冲模式隐藏普通多因子风控项，并为旧配置补齐换币默认值。
watch(
  () => props.hedgeMode,
  (hedgeMode) => {
    const g = props.config?.grid
    if (hedgeMode && g) {
      g.dynamic_whitelist = true
      g.pair_tp_enabled = false
      g.total_margin_limit_enable = false
      // 旧配置迁移：合并止盈换币开关为 hedge_tp_switch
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
      if (g.hedge_pair_tp_enabled == null) g.hedge_pair_tp_enabled = false
      if (!g.hedge_pair_tp_mode) g.hedge_pair_tp_mode = 'ratio'
      if (g.hedge_pair_tp_ratio == null) g.hedge_pair_tp_ratio = 3.0
      if (g.hedge_pair_tp_amount == null) g.hedge_pair_tp_amount = 10
      if (g.hedge_portfolio_tp_enabled == null) g.hedge_portfolio_tp_enabled = false
      if (!g.hedge_portfolio_tp_mode) g.hedge_portfolio_tp_mode = 'amount'
      if (g.hedge_portfolio_tp_ratio == null) g.hedge_portfolio_tp_ratio = 3.0
      if (g.hedge_portfolio_tp_amount == null) g.hedge_portfolio_tp_amount = 10
      if (g.hedge_optimal_min_score == null) g.hedge_optimal_min_score = 65
      if (g.hedge_swap_min_score_gain == null) g.hedge_swap_min_score_gain = 5.0
      if (g.hedge_leg_max_float_loss_ratio == null) g.hedge_leg_max_float_loss_ratio = 15.0
      if (g.hedge_leg_max_margin_ratio == null) g.hedge_leg_max_margin_ratio = 60.0
      if (g.hedge_adverse_max_hold_hours == null) g.hedge_adverse_max_hold_hours = 48.0
      if (g.hedge_naked_leg_max_minutes == null) g.hedge_naked_leg_max_minutes = 120
      if (g.hedge_net_exposure_band == null) g.hedge_net_exposure_band = 0.5
      if (g.hedge_portfolio_sl_enabled == null) g.hedge_portfolio_sl_enabled = false
      if (!g.hedge_portfolio_sl_mode) g.hedge_portfolio_sl_mode = 'ratio'
      if (g.hedge_portfolio_sl_ratio == null) g.hedge_portfolio_sl_ratio = 8.0
      if (g.hedge_portfolio_sl_amount == null) g.hedge_portfolio_sl_amount = 80
    }
  },
  { immediate: true }
)

// 开启动态白名单时补默认刷新间隔（老配置无此字段）
watch(
  () => props.config?.grid?.dynamic_whitelist,
  (val) => {
    const g = props.config?.grid
    if (val && !props.hedgeMode && g && g.dynamic_whitelist_interval_hours == null) {
      g.dynamic_whitelist_interval_hours = 2
    }
  },
  { immediate: true }
)

// 兼容旧配置：自动补全单币止盈默认字段
watch(
  () => props.config?.grid,
  (g) => {
    if (!g) return
    if (g.pair_tp_enabled === undefined) g.pair_tp_enabled = false
    if (!g.pair_tp_mode) g.pair_tp_mode = 'ratio'
    // 止盈模式：0 = 经典网格（减仓=网格步长），>0 = 高频剥头皮/持仓跟随
    if (g.tp_per_grid_pct === undefined) g.tp_per_grid_pct = 0
    const mode = String(g.grid_mode || '').toLowerCase()
    if (!['classic', 'scalping', 'follow'].includes(mode)) {
      g.grid_mode = Number(g.tp_per_grid_pct || 0) > 0 ? 'scalping' : 'classic'
    }
    if (g.grid_mode === 'classic') {
      if (Number(g.tp_per_grid_pct || 0) > 0) {
        lastScalpPct.value = Number(g.tp_per_grid_pct)
      }
      g.tp_per_grid_pct = 0
    } else if (!(Number(g.tp_per_grid_pct) > 0)) {
      g.tp_per_grid_pct = lastScalpPct.value || DEFAULT_SCALPING_TP_PCT
    }
    if (g.pair_tp_ratio === undefined) g.pair_tp_ratio = 3.0
    if (g.pair_tp_amount === undefined) g.pair_tp_amount = 10
    if (g.dynamic_whitelist_interval_hours == null) g.dynamic_whitelist_interval_hours = 2
    // 保证金占用风控兜底（老配置无此字段）
    if (g.pair_margin_limit_enable === undefined) g.pair_margin_limit_enable = false
    if (g.pair_margin_ratio === undefined) g.pair_margin_ratio = 10
    if (g.total_margin_limit_enable === undefined) g.total_margin_limit_enable = false
    if (g.total_margin_ratio === undefined) g.total_margin_ratio = 50
    if (g.total_margin_ratio_manual === undefined) g.total_margin_ratio_manual = false
    // 动态加仓步长兜底（老配置无此字段）
    if (g.dynamic_step_enable === undefined) g.dynamic_step_enable = false
    if (g.dynamic_step_factor === undefined) g.dynamic_step_factor = 0.2
    // 加仓金额衰减兜底（老配置无此字段）
    if (g.add_size_decay_enable === undefined) g.add_size_decay_enable = false
    if (g.add_size_decay_factor === undefined) g.add_size_decay_factor = 0.9
    // 加仓冷却兜底（老配置无此字段）
    if (g.add_cooldown_minutes === undefined) g.add_cooldown_minutes = 10
    // 动态金额兜底（老配置无此字段）
    if (g.dynamic_amount_enable === undefined) g.dynamic_amount_enable = false
    // 自适应区间兜底（老配置无此字段）
    if (g.adaptive_range_enable === undefined) g.adaptive_range_enable = false
    if (g.adaptive_range_min_pct === undefined) g.adaptive_range_min_pct = 0.02
    if (g.adaptive_range_max_pct === undefined) g.adaptive_range_max_pct = 0.30
    if (g.adaptive_range_multiplier === undefined) g.adaptive_range_multiplier = 1.0
    if (g.adaptive_range_smooth === undefined) g.adaptive_range_smooth = true
    if (g.adaptive_range_smooth_factor === undefined) g.adaptive_range_smooth_factor = 0.7
  },
  { immediate: true }
)

// 单币止盈阈值过低提示（对比双边 Taker 手续费）
const isPairTpTooLow = computed(() => {
  const g = props.config?.grid
  if (!g?.pair_tp_enabled) return false
  const lev = Number(props.leverage || 1)
  if (g.pair_tp_mode === 'ratio') {
    // 占用保证金对应的最低手续费率 ≈ FEE_RATE * leverage * 100%
    return Number(g.pair_tp_ratio || 0) <= FEE_RATE * lev * 100 * 0.2
  }
  const singleNotional = perGrid.value * lev
  return Number(g.pair_tp_amount || 0) <= singleNotional * FEE_RATE
})

// 实时换算参考提示文案
const pairTpHintText = computed(() => {
  const g = props.config?.grid
  if (!g?.pair_tp_enabled) return ''
  // 与策略 _grid_pair_allocated_capital 同口径：显式单格金额 × 网格数，
  // 否则使用传入的单币分配资金；不使用实时可用余额。
  const amountPerGrid = Number(g.amount_per_grid || 0)
  const count = Math.max(1, Number(g.grid_count || 1))
  const cap = Number.isFinite(amountPerGrid) && amountPerGrid > 0
    ? amountPerGrid * count
    : Number(props.capital || 0)
  const suffix = props.isScanner && g.dynamic_whitelist
    ? (g.hedge_mode ? '，对冲止盈/定时自动扫描换币' : '，平仓或定时自动扫描换币')
    : ''
  if (g.pair_tp_mode === 'ratio' && cap > 0) {
    const estUsdt = (cap * Number(g.pair_tp_ratio || 0)) / 100
    return `单币累计净利达 ≈ ${estUsdt.toFixed(2)} USDT 时全平${suffix}`
  }
  if (g.pair_tp_mode === 'amount' && cap > 0) {
    const estPct = (Number(g.pair_tp_amount || 0) / cap) * 100
    return `约占单币分配资金的 ${estPct.toFixed(2)}%${suffix}`
  }
  return `到达阈值后市价全平该交易对${suffix}`
})
</script>

<style scoped>
.grid-panel {
  padding: 4px 0;
}

/* 统一的表单行间距 */
.form-row {
  display: flex;
  gap: 16px;
  margin-bottom: 16px; /* 稍微增加一点行间距，看起来不局促 */
}
.form-item-half {
  flex: 1;
  min-width: 0;
  margin-bottom: 0;
}
.form-item-full {
  flex: 1;
  min-width: 0;
  margin-bottom: 0;
}

/* ★ 数字输入框：设定最大宽度，不要铺满整个屏幕 */
.num-input {
  width: 100% !important;
  max-width: 200px !important;
}

/* ★ 下拉框：保留适当的宽度即可 */
.flex-input {
  width: 100% !important;
  max-width: 240px !important;
}

/* 分区样式 */
.section-block {
  margin-bottom: 24px; /* 区块之间留出更多呼吸感 */
}
.section-block:last-child {
  margin-bottom: 0;
}

.section-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 12px;
  border-bottom: 1px solid var(--el-border-color-lighter);
  padding-bottom: 8px;
}
.section-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

/* 智能填入行 */
.smart-range-inline {
  display: flex;
  align-items: center;
  gap: 8px;
}
.smart-label {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.current-price-tip {
  font-size: 12px;
  color: var(--el-text-color-placeholder);
  font-variant-numeric: tabular-nums;
  margin-left: 8px;
}

/* ★ 统一的行内图标布局 */
.input-with-icon {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
}

/* 带提示的输入框容器（保留用于触发价） */
.input-with-hint {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

/* 内联提示文字（保留用于触发价） */
.inline-hint {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.4;
}
.inline-hint.is-info {
  color: var(--el-color-primary);
}
.inline-hint.is-error {
  color: var(--el-color-danger);
  font-weight: 500;
}
.inline-hint.is-warning {
  color: var(--el-color-warning);
  font-weight: 500;
}
.scalp-mode-box {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

/* 网格预览（折叠卡片） */
.grid-preview-wrapper {
  margin-top: 16px;
  background: var(--el-fill-color-extra-light);
  border-radius: 6px;
  border: 1px solid var(--el-border-color-lighter);
  overflow: hidden;
}

.grid-preview-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  cursor: pointer;
  user-select: none;
  transition: background-color 0.2s;
}
.grid-preview-header:hover {
  background: var(--el-fill-color-light);
}

.grid-preview-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
  min-width: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.grid-preview-stats-inline {
  font-size: 12px;
  font-weight: normal;
  color: var(--el-text-color-secondary);
}

.grid-preview-warn {
  color: var(--el-color-danger);
  font-size: 12px;
  display: inline-flex;
  align-items: center;
  gap: 2px;
}

.toggle-icon {
  transition: transform 0.3s;
  color: var(--el-text-color-secondary);
}
.toggle-icon.is-expanded {
  transform: rotate(180deg);
}

.grid-preview-content {
  padding: 0 12px 12px 12px;
  border-top: 1px dashed var(--el-border-color-lighter);
  padding-top: 12px;
}

.grid-preview__lines {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 12px;
  font-family: monospace;
  color: var(--el-text-color-primary);
  margin-bottom: 12px;
}
.grid-preview__lines span {
  padding: 2px 6px;
  background: var(--el-bg-color);
  border-radius: 4px;
  border: 1px solid var(--el-border-color-lighter);
}

/* ★ 基础信息图标悬浮效果（统一） */
.section-label__info {
  color: var(--el-text-color-placeholder);
  font-size: 15px;
  cursor: help;
  transition: color 0.2s;
  margin-left: 2px;
}
.section-label__info:hover {
  color: var(--el-color-primary);
}

/* ★ 网格预览上下区域 */
.grid-preview-divider {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 12px 0;
}
.divider-line {
  flex: 1;
  height: 1px;
  background: var(--el-border-color);
}
.divider-text {
  font-size: 12px;
  font-weight: 600;
  color: var(--el-color-primary);
}

.grid-preview-section {
  margin-bottom: 12px;
}
.grid-preview-section-title {
  font-size: 12px;
  font-weight: 600;
  margin-bottom: 6px;
  color: var(--el-text-color-regular);
}

.pair-tp-subbox {
  background: var(--el-fill-color-extra-light);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  padding: 10px 12px;
  margin-bottom: 12px;
}

.signal-driven-block {
  background: var(--el-fill-color-extra-light);
  border: 1px dashed var(--el-border-color);
  border-radius: 6px;
  padding: 10px 12px;
  margin-bottom: 12px;
}

.signal-driven-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}

.signal-driven-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.pair-tp-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 14px;
}

.pair-tp-input-group {
  display: flex;
  align-items: center;
  gap: 6px;
}

.unit-text {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

/* 对冲：两级止盈开关 + 参数卡片 + 状态（与下方换币/护栏保持一致节奏） */
.hedge-config {
  margin-bottom: 4px;
}

.hedge-config__switches {
  margin-bottom: 10px;
}

.hedge-config__row {
  margin-bottom: 12px;
}

/* 开关 + 紧凑数字输入，避免整行拉伸留白 */
.hedge-config__row .el-form-item__label {
  white-space: nowrap;
}

.hedge-config__row .input-with-icon .num-input {
  flex: 0 1 110px;
  min-width: 0;
}

.hedge-config__grid {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.hedge-tp-card {
  flex: 1 1 260px;
  min-width: 0;
  background: var(--el-fill-color-extra-light);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  padding: 10px 12px 4px;
}

.hedge-tp-card__title {
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-regular);
  margin-bottom: 8px;
}

.hedge-tp-card__row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 32px;
  margin-bottom: 8px;
}

.hedge-tp-card__label {
  flex: 0 0 72px;
  white-space: nowrap;
}
</style>