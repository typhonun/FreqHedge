# ⚠️ 修改时请同步 frontend/src/config/gridDefaults.js

# 对冲评分尺度高于多因子（ATR/ADX/EMA纠缠/Hurst 累加），最优入选分默认 65
HEDGE_OPTIMAL_MIN_SCORE = 65.0

# 趋势过滤完全耦合：enabled 为唯一总开关，前端只有一个按钮。
# 启用时同步打开动量层（enabled/fast/slow）+ 结构层（ema_enable/daily_enable）；
# 关闭时全部关闭。旧配置缺 enabled 时，任一子层开启即视为总开关开启并向上耦合。
TREND_FILTER_SWITCH_KEYS = (
    "enabled",
    "fast_window_enable",
    "slow_window_enable",
    "ema_enable",
    "daily_enable",
)


def trend_filter_master_enabled(trend_filter) -> bool:
    """返回耦合后的趋势过滤总开关状态（兼容旧配置的部分开启状态）。"""
    if not isinstance(trend_filter, dict):
        return False
    if "enabled" in trend_filter and trend_filter.get("enabled") is not None:
        return bool(trend_filter.get("enabled"))
    return any(bool(trend_filter.get(key, False)) for key in TREND_FILTER_SWITCH_KEYS)


def normalize_trend_filter(trend_filter) -> bool:
    """就地把 trend_filter 的全部子开关同步为总开关状态，返回总开关状态。"""
    if not isinstance(trend_filter, dict):
        return False
    master = trend_filter_master_enabled(trend_filter)
    for key in TREND_FILTER_SWITCH_KEYS:
        trend_filter[key] = master
    return master


def normalize_grid_trend_filter(grid: dict) -> bool:
    """就地归一化 grid.trend_filter（grid 为网格策略参数字典，无该字段时无操作）。"""
    if not isinstance(grid, dict):
        return False
    trend_filter = grid.get("trend_filter")
    if not isinstance(trend_filter, dict):
        return False
    return normalize_trend_filter(trend_filter)


def normalize_hedge_tp_config(grid: dict) -> None:
    """对冲止盈换币开关迁移：合并为单一 hedge_tp_switch。

    旧键 hedge_pair_tp_switch / hedge_portfolio_tp_switch / hedge_joint_switch
    按优先级迁移到 hedge_tp_switch；新键已存在时以新键为准，旧键统一清理。
    """
    if not isinstance(grid, dict):
        return
    if grid.get("hedge_tp_switch") is None:
        for legacy in (
            "hedge_pair_tp_switch",
            "hedge_portfolio_tp_switch",
            "hedge_joint_switch",
        ):
            if grid.get(legacy) is not None:
                grid["hedge_tp_switch"] = bool(grid.get(legacy))
                break
    for legacy in (
        "hedge_pair_tp_switch",
        "hedge_portfolio_tp_switch",
        "hedge_joint_switch",
    ):
        grid.pop(legacy, None)


BOT_DEFAULTS = {
    "capital": 1000,
    "stakeAmount": 50,
    "leverage": 1,
    "maxOpenTrades": 3,
    "dryRun": True,
    "enableLong": True,
    "enableShort": False,
    # Exchange accounts running Binance dual-side (hedge) position mode require
    # every futures bot to trade with positionSide. Default to hedge mode so
    # generated configs work out of the box; single-direction bots may still
    # opt out explicitly via hedgeMode=False.
    "hedgeMode": True,
    "tradingMode": "futures",
    "marginMode": "cross",
    "strategyType": "dca",
}

RISK_DEFAULTS = {
    "tp_enabled": False,
    "tp_mode": "amount",
    "tp_amount": 0,
    "tp_ratio": 0,
    "sl_enabled": False,
    "sl_mode": "amount",
    "sl_amount": 0,
    "sl_ratio": 0,
    "trail_enabled": False,
    "trail_mode": "ratio",
    "trail_activate_amount": 10,
    "trail_activate_ratio": 1,
    "trail_drawdown_amount": 5,
    "trail_drawdown_ratio": 0.5,
    "auto_stop_on_tp": True,
    "auto_stop_on_sl": True,
    "auto_stop_on_trail": True,
}

# ★ 网格机器人默认值（与前端 gridDefaults.js 保持一致）
GRID_DEFAULTS = {
    "lower_price": 0,
    "upper_price": 0,
    "grid_count": 20,
    "spacing_algo": "arithmetic",
    # 网格成交模式：classic = 经典网格；scalping = 高频剥头皮；follow = 持仓跟随
    "grid_mode": "classic",
    # 止盈模式：0 = 经典网格（减仓距离 = 网格步长）；>0 = 高频剥头皮/持仓跟随（建仓价百分比）
    "tp_per_grid_pct": 0.0,
    "stop_below_lower": False,
    "stop_above_upper": False,
    "start_mode": "grid",          # 'grid' | 'trigger' | 'immediate'
    # ★ 默认 = grid_count（不额外限制，对齐币安；调小可作风控）
    "max_open_grids": 20,
    # ★ 保留旧字段：老数据兼容
    "amount_per_grid": 0,
    "trigger_price": 0,
    "restart_after_all_tp": False,
    "trailing_up": False,
    "trailing_down": False,
    "min_notional_value": 10,
    "dynamic_whitelist": False,    # ★ 动态白名单开关
    "dynamic_whitelist_interval_hours": 2,  # ★ 定时刷新间隔（小时），0=仅平仓触发

    # ★ 信号驱动换币：开仓信号出现即凭评分缓存准入，不再等定时刷新；
    #   定时扫描降级为后台评分维护。默认关闭（旧行为），开启后候选池=cap×pool_mult。
    "signal_driven_entry_enable": False,
    "signal_candidate_pool_mult": 3,          # 候选池倍数（相对最大持仓数），1~10
    "signal_min_score": 60.0,                 # 准入最低扫描评分（0~100）
    "signal_score_ttl_hours": 6.0,            # 评分缓存有效期（小时），过期触发定向补扫
    "signal_fresh_bars": 2,                   # 信号保鲜期（根 K），超期不再补开，防追价
    "signal_max_drift_steps": 0.5,            # 补开价格漂移上限（网格步数）
    "signal_pair_cooldown_hours": 2.0,        # 同对定向补扫冷却（小时）
    "signal_close_pick_fresh_first": True,    # 平仓后先用新鲜信号开仓，无信号才全量扫描
    # ★ 平仓换币（仅多因子模式）：平仓 flat 后无条件移出该对白名单成员；
    #   本开关决定是否随即全池扫描补位（关=只移出，等信号/定向补扫自然补位）
    "close_swap_enabled": True,
    "scanner_enabled": False,
    # 多因子模式手选常驻白名单（非对冲，按方向区分）：恒占槽位、豁免评分/淘汰/换币/入场趋势 veto
    "pinned_pairs": [],
    "pinned_pairs_short": [],
    "scanner_volume_top_n": 200,
    "scanner_mcap_top_n": 200,
    "scanner_accumulate": False,   # ★ 最优筛选：每轮全池取最高且达标 1 个逐步累积，cap=maxOpenTrades
    "scanner_optimal_min_score": 55.0,  # ★ 最优筛选每轮新增币的最低评分门槛
    # 选币层日线长期趋势过滤（1D EMA20/50/200；默认关闭保持旧行为）
    "scanner_daily_trend_enable": False,
    "scanner_daily_ema_fast": 20,
    "scanner_daily_ema_mid": 50,
    "scanner_daily_ema_slow": 200,
    # ★ 换币最小增益门（非对冲多因子）：替换未持仓成员时新候选须高出被替换者至少该增益，防抖动换手
    "scanner_swap_min_score_gain": 5.0,
    # ★ 未持仓成员滞回淘汰：连续 N 轮掉出全池/低于(门槛-滞回带)则移出白名单（0=关闭）
    "scanner_evict_stale_rounds": 2,
    "scanner_evict_hysteresis": 5.0,

    # ★ 单币止盈默认值兜底
    "pair_tp_enabled": False,
    "pair_tp_mode": "ratio",       # 'ratio' | 'amount'
    "pair_tp_ratio": 3.0,
    "pair_tp_amount": 10,

    # ★ 多因子区间策略默认值兜底
    "smart_range_mode": "moderate",  # 'aggressive' | 'moderate' | 'conservative'

    # ★ 对冲模式：前端创建「名称-多」「名称-空」两个独立机器人，
    #   共用对冲评分榜做动态白名单，轮换时两侧同步切换到同一交易对
    "hedge_mode": False,
    "hedge_side": "",        # 'long' | 'short'（本机器人方向）
    "hedge_group": "",       # 对冲组名（主配置名称）
    "hedge_peer_id": None,   # 对侧机器人 bot_id

    # ★ 对冲专用止盈（与外部 combo 联合止盈解耦，Phase 0）
    # 单币对冲止盈：同一交易对多空两腿合并的本轮净利达标 → 平该对并可选换币
    "hedge_pair_tp_enabled": False,     # 单对止盈（默认关闭）
    "hedge_pair_tp_mode": "ratio",      # 'ratio'（相对该对分配资金%）| 'amount'（USDT）
    "hedge_pair_tp_ratio": 3.0,
    "hedge_pair_tp_amount": 10,
    # 对冲组合止盈：整组所有交易对合并的本轮净利达标 → 平全组
    "hedge_portfolio_tp_enabled": False,
    "hedge_portfolio_tp_mode": "amount",  # 'ratio' | 'amount'
    "hedge_portfolio_tp_ratio": 3.0,
    "hedge_portfolio_tp_amount": 10,
    "hedge_tp_switch": True,              # 单币/组合止盈达标平仓后是否换币（共用）

    # ★ 对冲最优筛选模式（复用 scanner_accumulate 开关，评分门槛独立标定）
    "hedge_optimal_min_score": HEDGE_OPTIMAL_MIN_SCORE,

    # ★ 换币成本门 + 单腿护栏（Phase 2；默认开启作为尾部兜底）
    "hedge_swap_min_score_gain": 5.0,          # 新对评分需高出被换对的最小增益（0=关闭）
    "hedge_leg_max_float_loss_ratio": 15.0,    # 单腿浮亏上限（相对该对腿预算%，0=关闭）
    "hedge_leg_max_margin_ratio": 60.0,        # 单腿保证金占用上限（%，0=关闭，超限暂停加仓）
    "hedge_adverse_max_hold_hours": 48.0,      # 逆势腿最长持有小时（0=关闭，超时释放最亏格）

    # ★ 强制配对/裸腿/净敞口/组合止损（尾部兜底）
    # 配对规则：单币对冲止盈仅在双腿同时持仓时触发；单腿状态禁止加仓并超时平掉裸腿
    "hedge_naked_leg_max_minutes": 120,        # 裸腿超时分钟（0=关闭）
    "hedge_net_exposure_band": 0.5,            # 单对净敞口容忍带 0~1（超带禁止超重侧加仓；0=关闭）
    "hedge_portfolio_sl_enabled": False,       # 组合止损兜底（整组本轮亏损达阈值 → 全平，默认关闭）
    "hedge_portfolio_sl_mode": "ratio",        # 'ratio'（相对组合总资金%）| 'amount'（USDT）
    "hedge_portfolio_sl_ratio": 8.0,
    "hedge_portfolio_sl_amount": 80,

    # ★ 保证金占用风控（可选启用；超限停止加仓/开新仓）
    "pair_margin_limit_enable": False,   # 单交易对最大保证金占用率开关
    "pair_margin_ratio": 10.0,           # 单交易对占用率上限（%），默认 10%
    "total_margin_limit_enable": False,  # 全部持仓最大保证金占用比例开关
    "total_margin_ratio": 50.0,          # 全部持仓占用率上限（%），默认 50%；启用时前端自动=pair_margin_ratio×最大持仓数
    "total_margin_ratio_manual": False,   # 用户是否手动指定过占用率（前端自动调整用，后端忽略）

    # ★ 动态加仓步长（连续加仓时加宽间距，仅影响加仓，减仓不变）
    "dynamic_step_enable": False,          # 动态加仓步长开关
    "dynamic_step_factor": 0.1,            # 步长增长系数：mult = 1 + factor * streak^1.5

    # ★ 加仓金额衰减（倒金字塔 Anti-Martingale：越深仓位单次加仓越小）
    "add_size_decay_enable": False,        # 加仓金额衰减开关
    "add_size_decay_factor": 0.9,          # 每格衰减比例：金额 = 基础金额 × factor^grid_add_streak

    # ★ 加仓冷却（击穿加仓线但距上次建仓/加仓不足该分钟数时忽略，冷却结束后补加）
    "add_cooldown_minutes": 10.0,          # 加仓冷却时间（分钟），默认 10；0=关闭

    # ★ 动态金额：每格 = (dry_run_wallet + 本机累计盈亏) / (网格数 × 最大持仓数)，只随本机盈亏缩放，关闭走静态 stake_amount
    "dynamic_amount_enable": False,

    # ★ 自适应区间（基于波动率 ATR 动态放大加仓间距，只扩大不缩小；
    #   不再改变网格上下限，减仓间距不受影响）
    "adaptive_range_enable": False,         # 自适应区间开关
    "adaptive_range_min_pct": 0.02,         # ATR 隐含宽度下限（相对于价格，2%）
    "adaptive_range_max_pct": 0.30,         # ATR 隐含宽度上限（相对于价格，30%）
    "adaptive_range_multiplier": 1.0,       # ATR 隐含宽度倍数调整
    "adaptive_range_smooth": True,          # 平滑处理开关
    "adaptive_range_smooth_factor": 0.7,    # 平滑系数（0-1，越大越平滑）

    # ★ 趋势过滤（做空遇暴涨/做多遇暴跌时暂停加仓并拒绝新开仓）
    #   完全耦合：前端只有一个按钮，enabled 为总开关；开启时动量层与 EMA 结构层同时生效
    #   （见 normalize_trend_filter），enabled/ema_enable/daily_enable 等子 key 仅作策略内派生。
    "trend_filter": {
        "enabled": False,
        # EMA 小/中/大周期排列结构过滤：4h 连续逆向排列时阻断加仓/开仓
        "ema_enable": False,
        "ema_fast": 20,              # 小周期 EMA
        "ema_mid": 50,               # 中周期 EMA（复位基准线）
        "ema_slow": 100,             # 大周期 EMA
        "ema_enter_bars": 2,         # 进入阻断需连续确认的已收盘 4h 根数
        "ema_exit_bars": 2,          # 解除阻断需连续确认的已收盘 4h 根数
        "ema_exit_atr_buffer": 0.5,  # 复位缓冲：收盘价需越过 EMA中轨 ± buffer×ATR(14,4h)
        "ema_max_block_hours": 72,   # 阻断超时强制复核（小时），0=不超时
        # 多窗口动量（Tier1 快拉 / Tier2 慢阴涨），与主模式 OR 取严，复位=暂停阈值一半
        "fast_window_enable": False,  # 快窗口：4h 单根 / 12h
        "fast_bar_pct": 6.0,          # 4h 单根逆向涨跌幅暂停阈值（%）
        "fast_3b_pct": 12.0,          # 12h 逆向涨跌幅暂停阈值（%）
        "slow_window_enable": False,  # 慢窗口：5日 / 7日累计收益
        "slow_30b_pct": 12.0,         # 5日逆向累计涨跌幅暂停阈值（%）
        "slow_42b_pct": 15.0,         # 7日逆向累计涨跌幅暂停阈值（%）
        # 日线级趋势过滤：1d EMA 快/中周期排列，捕捉数周级慢趋势
        "daily_enable": False,
        "daily_ema_fast": 20,         # 日线小周期 EMA
        "daily_ema_mid": 50,          # 日线中周期 EMA（复位基准线）
        "daily_enter_bars": 2,        # 进入阻断需连续确认的已收盘日 K 根数
        "daily_exit_bars": 2,         # 解除阻断需连续确认的已收盘日 K 根数
        "daily_exit_atr_buffer": 0.5, # 复位缓冲：收盘价需越过 EMA中轨 ± buffer×ATR(14,1d)
        "daily_max_block_hours": 0,   # 阻断超时强制复核（小时），0=不超时
    },

    # ★ 超时释放一格：长时间无成交时，按规则每次释放一格浮亏格走减仓链路；
    #   释放成交刷新 last_fill_time，再超时再释放下一格（不清全仓）
    "time_stop": {
        "enable": False,
        "timeout_hours": 168.0,   # 距上次成交超过该小时数视为超时
        "slot_rule": "oldest",   # 释放规则（前端不可配）：oldest=最老优先 | max_loss=浮亏最深优先
    },

    # ★ 弹性仓位（僵尸仓位派生扩张槽位）：有效最大持仓 = 基础上限(=最大持仓数) + min(僵尸数, 扩张上限)，
    #   硬上限由 config_service 写入 max_open_trades = 基数 + 扩张上限。僵尸 = 距 last_fill_time 超
    #   zombie_idle_hours，且（浮亏中 或 处于趋势/EMA 阻断）。
    #   扩张槽位仅放宽新开仓，不强平既有持仓；退出后有效上限自然回落。
    #   后端固定规则（不暴露配置）：扫描模式候选分数 ≥ 60；全仓占用率由 total_margin_limit 开关自然拦截。
    "elastic_slots": {
        "enable": False,
        "max_expand": 2,            # 扩张上限（硬上限 = 最大持仓数 + 本值）
        "zombie_idle_hours": 168.0, # 僵尸判定：距上次成交超过该小时数（默认 7 天）
    },
}


def bot_default(name):
    return BOT_DEFAULTS[name]


def risk_default(name):
    return RISK_DEFAULTS[name]