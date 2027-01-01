// frontend/src/config/gridDefaults.js
// ⚠️ 修改时请同步 backend/app/core/defaults.py 的 GRID_DEFAULTS

export const GRID_DEFAULTS = Object.freeze({
  lower_price: 0,
  upper_price: 0,
  grid_count: 20,
  spacing_algo: 'arithmetic',
  // 网格成交模式：classic = 经典网格；scalping = 高频剥头皮；follow = 持仓跟随
  grid_mode: 'classic',
  // 止盈模式：0 = 经典网格（减仓距离 = 网格步长）；>0 = 高频剥头皮/持仓跟随（建仓价百分比）
  tp_per_grid_pct: 0,
  stop_below_lower: false,
  stop_above_upper: false,
  start_mode: 'grid',        // 三种模式：'grid' | 'trigger' | 'immediate'
  max_open_grids: 20,
  amount_per_grid: 0,
  trigger_price: 0,
  min_notional_value: 10,
  restart_after_all_tp: false,
  trailing_up: false,
  trailing_down: false,
  dynamic_whitelist: false,  // 动态白名单开关
  dynamic_whitelist_interval_hours: 2,  // 定时刷新间隔（小时），0=仅平仓触发

  // ★ 信号驱动换币：开仓信号出现即凭评分缓存准入，不再等定时刷新
  signal_driven_entry_enable: false,
  signal_candidate_pool_mult: 3,
  signal_min_score: 60,
  signal_score_ttl_hours: 6,
  signal_fresh_bars: 2,
  signal_max_drift_steps: 0.5,
  signal_pair_cooldown_hours: 2,
  signal_close_pick_fresh_first: true,
  // ★ 平仓换币（仅多因子模式）：平仓即移出该对白名单成员，本开关决定是否立即全池扫描补位
  close_swap_enabled: true,
  scanner_enabled: false,
  // 多因子手选常驻白名单（非对冲，按方向）：恒占槽位、豁免评分/淘汰/换币/入场趋势 veto
  pinned_pairs: [],
  pinned_pairs_short: [],
  scanner_volume_top_n: 200,
  scanner_mcap_top_n: 200,
  // ★ 最优筛选：每轮全池取最高且达标的 1 个逐步累积，白名单上限=最大持仓数
  scanner_accumulate: false,
  scanner_optimal_min_score: 55, // 最优筛选每轮新增币的最低评分门槛
  // 换币最小增益门（非对冲多因子）：替换未持仓成员时新候选须高出被替换者至少该增益
  scanner_swap_min_score_gain: 5,
  // 未持仓成员滞回淘汰：连续 N 轮掉出全池/低于(门槛-滞回带)则移出白名单（0=关闭）
  scanner_evict_stale_rounds: 2,
  scanner_evict_hysteresis: 5,
  // 候选池硬过滤（0/禁用时按含义生效）
  scanner_min_atr_pct: 3,
  scanner_max_hurst: 0.65,
  scanner_max_adx: 0,
  scanner_daily_trend_enable: false,
  scanner_daily_ema_fast: 20,
  scanner_daily_ema_mid: 50,
  scanner_daily_ema_slow: 200,
  // 白名单/开仓门禁与每轮新增/替换数量（0=自动）
  entry_max_range_pos_long: 0.85,
  entry_min_range_pos_short: 0.15,
  scanner_per_round_batch: 0,

  // ★ 单币止盈默认值兜底
  pair_tp_enabled: false,
  pair_tp_mode: 'ratio',     // 'ratio' | 'amount'
  pair_tp_ratio: 3.0,
  pair_tp_amount: 10,

  // ★ 多因子区间策略默认值兜底（手动模式下 BotConfig buildPayload 会移除该字段）
  smart_range_mode: 'moderate', // 'aggressive' | 'moderate' | 'conservative'

  // ★ 对冲模式：创建「名称-多」「名称-空」两个独立机器人，
  //   共用对冲评分榜做动态白名单，轮换时两侧同步切换到同一交易对
  hedge_mode: false,
  hedge_side: '',        // 'long' | 'short'（本机器人方向）
  hedge_group: '',       // 对冲组名（主配置名称）
  hedge_peer_id: null,   // 对侧机器人 bot_id
  // ★ 对冲专用止盈（与外部 combo 联合止盈解耦）
  hedge_pair_tp_enabled: false,   // 单币对冲止盈：同交易对多空合并本轮净利达标
  hedge_pair_tp_mode: 'ratio',    // 'ratio' | 'amount'
  hedge_pair_tp_ratio: 3.0,
  hedge_pair_tp_amount: 10,
  hedge_portfolio_tp_enabled: false, // 对冲组合止盈：整组合并本轮净利达标（兜底，默认关闭）
  hedge_portfolio_tp_mode: 'amount',
  hedge_portfolio_tp_ratio: 3.0,
  hedge_portfolio_tp_amount: 10,
  hedge_tp_switch: true,          // 单币/组合止盈达标平仓后是否换币（共用）
  // 对冲最优筛选模式：复用 scanner_accumulate 开关，评分门槛独立标定（对冲评分尺度高于多因子）
  hedge_optimal_min_score: 65,
  // Phase 2: 换币成本门 + 单腿护栏（默认开启作为尾部兜底）
  hedge_swap_min_score_gain: 5.0,
  hedge_leg_max_float_loss_ratio: 15.0,
  hedge_leg_max_margin_ratio: 60.0,
  hedge_adverse_max_hold_hours: 48.0,
  // 强制配对/裸腿/净敞口/组合止损兜底
  hedge_naked_leg_max_minutes: 120,
  hedge_net_exposure_band: 0.5,
  hedge_portfolio_sl_enabled: false,
  hedge_portfolio_sl_mode: 'ratio',
  hedge_portfolio_sl_ratio: 8.0,
  hedge_portfolio_sl_amount: 80,

  // ★ 保证金占用风控（可选启用；超限停止加仓/开新仓）
  pair_margin_limit_enable: false,  // 单交易对最大保证金占用率开关
  pair_margin_ratio: 10,            // 单交易对占用率上限（%），默认 10%
  total_margin_limit_enable: false, // 全部持仓最大保证金占用比例开关
  total_margin_ratio: 50,          // 全部持仓占用率上限（%），默认 50%；启用时自动=pair_margin_ratio×最大持仓数
  total_margin_ratio_manual: false,

  // ★ 动态加仓步长（连续加仓时加宽间距，仅影响加仓，减仓不变）
  dynamic_step_enable: false,     // 动态加仓步长开关
  dynamic_step_factor: 0.1,       // 步长增长系数：mult = 1 + factor * streak^1.5

  // ★ 加仓金额衰减（倒金字塔 Anti-Martingale：越深仓位单次加仓越小）
  add_size_decay_enable: false,   // 加仓金额衰减开关
  add_size_decay_factor: 0.9,     // 每格衰减比例：金额 = 基础金额 × factor^grid_add_streak

  // ★ 加仓冷却（击穿加仓线但距上次建仓/加仓不足该分钟数时忽略，冷却结束后补加）
  add_cooldown_minutes: 10,       // 加仓冷却时间（分钟），默认 10；0=关闭

  // ★ 动态金额：每格 = (初始资金 dry_run_wallet + 本机累计盈亏) / (网格数 × 最大持仓数)，
  //   只随本机器人自身盈亏缩放（已实现+浮动，分格口径），不受同账户其他机器人影响；
  //   例：初始 1000、20 格、单币：无盈亏→50；本机累计 +500→75；-200→40。关闭时走静态 stake_amount。
  //   仅对新建仓/加仓格生效，已有格位金额不回溯调整。
  dynamic_amount_enable: false,

  // ★ 自适应区间（基于波动率 ATR 动态放大加仓间距，只扩大不缩小；
  //   不再改变网格上下限，减仓间距不受影响）
  adaptive_range_enable: false,     // 自适应区间开关
  adaptive_range_min_pct: 0.02,     // ATR 隐含宽度下限（相对于价格，2%）
  adaptive_range_max_pct: 0.30,     // ATR 隐含宽度上限（相对于价格，30%）
  adaptive_range_multiplier: 1.0,   // ATR 隐含宽度倍数调整
  adaptive_range_smooth: true,      // 平滑处理开关
  adaptive_range_smooth_factor: 0.7, // 平滑系数（0-1，越大越平滑）

  // ★ 趋势过滤（做空遇暴涨/做多遇暴跌时暂停加仓并拒绝新开仓）
  //   完全耦合：前端只有一个按钮，enabled 为总开关；开启时动量层与 EMA 结构层同时生效
  //   （后端 normalize_trend_filter 同步全部子 key），子 key 仅作策略内派生。
  //   ⚠️ 修改时请同步 backend/app/core/defaults.py 的 GRID_DEFAULTS
  trend_filter: {
    enabled: false,
    // EMA 小/中/大周期排列结构过滤：4h 连续逆向排列时阻断加仓/开仓
    ema_enable: false,
    ema_fast: 20,              // 小周期 EMA
    ema_mid: 50,               // 中周期 EMA（复位基准线）
    ema_slow: 100,             // 大周期 EMA
    ema_enter_bars: 2,         // 进入阻断需连续确认的已收盘 4h 根数
    ema_exit_bars: 2,          // 解除阻断需连续确认的已收盘 4h 根数
    ema_exit_atr_buffer: 0.5,  // 复位缓冲：收盘价需越过 EMA中轨 ± buffer×ATR(14,4h)
    ema_max_block_hours: 72,   // 阻断超时强制复核（小时），0=不超时
    // 多窗口动量（Tier1 快拉 / Tier2 慢阴涨），与主模式 OR 取严，复位=暂停阈值一半
    fast_window_enable: false,  // 快窗口：4h 单根 / 12h
    fast_bar_pct: 6.0,          // 4h 单根逆向涨跌幅暂停阈值（%）
    fast_3b_pct: 12.0,          // 12h 逆向涨跌幅暂停阈值（%）
    slow_window_enable: false,  // 慢窗口：5日 / 7日累计收益
    slow_30b_pct: 12.0,         // 5日逆向累计涨跌幅暂停阈值（%）
    slow_42b_pct: 15.0,         // 7日逆向累计涨跌幅暂停阈值（%）
    // 日线级趋势过滤：1d EMA 快/中周期排列，捕捉数周级慢趋势
    daily_enable: false,
    daily_ema_fast: 20,         // 日线小周期 EMA
    daily_ema_mid: 50,          // 日线中周期 EMA（复位基准线）
    daily_enter_bars: 2,        // 进入阻断需连续确认的已收盘日 K 根数
    daily_exit_bars: 2,         // 解除阻断需连续确认的已收盘日 K 根数
    daily_exit_atr_buffer: 0.5, // 复位缓冲：收盘价需越过 EMA中轨 ± buffer×ATR(14,1d)
    daily_max_block_hours: 0,   // 阻断超时强制复核（小时），0=不超时
  },

  // ★ 超时释放一格：长时间无成交时，按规则每次释放一格浮亏格走减仓链路；
  //   释放成交刷新 last_fill_time，再超时再释放下一格（不清全仓）
  //   ⚠️ 修改时请同步 backend/app/core/defaults.py 的 GRID_DEFAULTS
  time_stop: {
    enable: false,
    timeout_hours: 168,        // 距上次成交超过该小时数视为超时
    slot_rule: 'oldest',      // 释放规则（后端固定）：'oldest' = 最老优先 | 'max_loss' = 浮亏最深优先
  },

  // ★ 弹性仓位（僵尸仓位派生扩张槽位）：
  //   有效最大持仓 = 基础上限(=最大持仓数) + min(僵尸数, 扩张上限)，硬上限由后端写为 max_open_trades = 基数 + 扩张上限。
  //   僵尸仓位 = 距 last_fill_time 超过 zombie_idle_hours 天，且（浮亏中 或 处于趋势/EMA 阻断）。
  //   扩张槽位仅放宽新开仓，不强平既有持仓；僵尸退出后有效上限自然回落。
  //   后端固定规则（不暴露前端）：扫描模式候选分数 ≥ 60；全部持仓占用率由「占用率」开关自然拦截。
  elastic_slots: {
    enable: false,
    max_expand: 2,                // 扩张上限（硬上限 = 最大持仓数 + 本值）
    zombie_idle_hours: 168,       // 僵尸判定：距上次成交超过该小时数（默认 7 天）
  },
})

export function getDefaultGridConfig() {
  return {
    timeframe: '5m',
    grid: JSON.parse(JSON.stringify(GRID_DEFAULTS)),
  }
}