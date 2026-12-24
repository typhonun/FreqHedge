"""DCA 状态与订单原子化（pending 机制）测试。

通过 AST 抽取 DcaTpBotBase 的相关方法到轻量假类，避免导入 freqtrade。
覆盖：下单前不推进状态、成交回调确认、拒单/未成交回滚与退避、数量对账兜底。
"""
import ast
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
STRATEGY_FILE = ROOT / "strategies" / "DcaTpBotBase.py"

_METHOD_NAMES = {
    "_clean_val",
    "_get",
    "_get_float",
    "_get_int",
    "_get_bool",
    "_cfg_int",
    "_cfg_float",
    "_serial",
    "_set",
    "_safe_int",
    "_load_pending_action",
    "_queue_pending_action",
    "_apply_pending_action",
    "_discard_pending_action",
    "_confirm_pending_from_order",
    "_reconcile_pending_action",
    "dca_add",
    "tp_reduce",
}


def _load_strategy_class():
    tree = ast.parse(STRATEGY_FILE.read_text(encoding="utf-8"))
    class_node = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DcaTpBotBase"
    )
    body = []
    for node in class_node.body:
        if isinstance(node, ast.FunctionDef) and node.name in _METHOD_NAMES:
            body.append(node)
        elif isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id.startswith("_DCA_") for t in node.targets
        ):
            body.append(node)
    fake_class = ast.ClassDef(
        name="FakeDcaStrategy",
        bases=[],
        keywords=[],
        body=body,
        decorator_list=[],
        type_params=[],
    )
    module = ast.Module(body=[fake_class], type_ignores=[])
    ast.fix_missing_locations(module)
    logger = SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        exception=lambda *a, **k: None,
    )
    ns = {
        "json": json,
        "pd": pd,
        "datetime": datetime,
        "Timestamp": pd.Timestamp,
        "_time": __import__("time"),
        "logger": logger,
        "np": __import__("numpy"),
        "RED": "",
        "GREEN": "",
        "YELLOW": "",
        "CYAN": "",
        "RESET": "",
    }
    exec(compile(module, str(STRATEGY_FILE), "exec"), ns)
    return ns["FakeDcaStrategy"]


class FakeTrade:
    def __init__(self, amount=1.0, open_rate=100.0, stake_amount=50.0):
        self.id = 1
        self.pair = "BTC/USDT"
        self.amount = amount
        self.open_rate = open_rate
        self.stake_amount = stake_amount
        self.has_open_orders = False
        self.is_open = True
        self.open_date_utc = datetime(2026, 1, 1, 0, 0)
        self._custom = {}

    def get_custom_data(self, key, default=None):
        return self._custom.get(key, default)

    def set_custom_data(self, key, value):
        if value is None:
            self._custom.pop(key, None)
        else:
            self._custom[key] = value


class FakeColumn:
    def __init__(self, value):
        self._value = value

    @property
    def iat(self):
        return [self._value]


class FakeDF:
    def __init__(self, rsi=10.0, j=-1.0):
        self._cols = {"rsi": FakeColumn(rsi), "j_tf": FakeColumn(j)}
        self.columns = set(self._cols)

    def __getitem__(self, key):
        return self._cols[key]


def _make_strategy(runtime_cfg, *, is_short=False, roi=(0.05, 10)):
    FakeStrategy = _load_strategy_class()
    FakeStrategy._is_backtesting = lambda self: False
    FakeStrategy.get_runtime_config = lambda self: runtime_cfg
    FakeStrategy._cfg = lambda self, cfg, *keys, default=None: cfg.get(keys[0], default) if keys else cfg
    FakeStrategy._pair_position_exceeded = lambda self, trade, rate=None: False
    FakeStrategy._available_stake = lambda self: 1000.0
    FakeStrategy._amount_mode = lambda self: "amount"
    FakeStrategy._collateral_total = lambda self: 1000.0
    FakeStrategy._qty_from_usdt = lambda self, usdt, price, lev=None: usdt / price
    FakeStrategy.leverage = lambda self, pair, *a, **k: 1.0
    FakeStrategy._get_candle_ts = lambda self, obj: 1700000000
    FakeStrategy._pair_switch_mode = lambda self: "manual"
    FakeStrategy._roi_target = lambda self, cfg, elapsed: roi
    FakeStrategy._is_short = property(lambda self: is_short)
    return FakeStrategy()


def _dca_config():
    return {
        "amount_mode": "amount",
        "dca": {
            "enable": True,
            "max_count": 7,
            "cooldown_minutes": 60,
            "price_offset": 1.0,
            "price_multiplier": 1.0,
            "levels": [],
            "amount_mode": "auto",
            "amount_multiplier": 1.0,
            "base_amount": 10.0,
            "condition": "or",
        },
    }


def _current_time():
    return datetime(2026, 1, 1, 0, 0)


def test_dca_add_only_records_pending_and_confirms_on_fill():
    strategy = _make_strategy(_dca_config())
    trade = FakeTrade(amount=1.0, open_rate=100.0)
    result = strategy.dca_add(
        trade, FakeDF(rsi=10.0, j=-1.0), {"close": 90.0},
        _current_time(), 90.0,
    )
    assert result == (10.0, "dca_u=1")
    # 下单前不推进任何业务状态，只写 pending
    assert trade.get_custom_data("dca_count") is None
    assert trade.get_custom_data("dca_done") is None
    assert trade.get_custom_data("tp_count") is None
    pending = json.loads(trade.get_custom_data("dca_pending_action"))
    assert pending["tag"] == "dca_u=1"
    assert pending["prev_amount"] == 1.0
    assert pending["changes"]["dca_count"] == 1

    # 成交回调按 tag 确认后才落库
    applied = strategy._confirm_pending_from_order(
        trade, "dca_u=1",
        SimpleNamespace(status="closed", ft_order_tag="dca_u=1"),
    )
    assert applied is True
    assert trade.get_custom_data("dca_count") == 1
    assert trade.get_custom_data("dca_done") is True
    assert trade.get_custom_data("tp_count") == 0
    assert trade.get_custom_data("dca_pending_action") is None


def test_dca_pending_rolls_back_when_order_not_filled():
    strategy = _make_strategy(_dca_config())
    trade = FakeTrade(amount=1.0, open_rate=100.0)
    strategy.dca_add(
        trade, FakeDF(rsi=10.0, j=-1.0), {"close": 90.0},
        _current_time(), 90.0,
    )
    assert trade.get_custom_data("dca_count") is None

    # 无在途订单且持仓数量未变化 → 拒单/撤单/进程中断，回滚 pending 并退避
    blocked = strategy._reconcile_pending_action(trade, _current_time())
    assert blocked is False
    assert trade.get_custom_data("dca_count") is None
    assert trade.get_custom_data("dca_done") is None
    assert trade.get_custom_data("dca_pending_action") is None
    retry_after = trade.get_custom_data("dca_action_retry_after")
    assert retry_after > _current_time().timestamp()


def test_dca_pending_reconciles_fill_when_order_filled_callback_lost():
    strategy = _make_strategy(_dca_config())
    trade = FakeTrade(amount=1.0, open_rate=100.0)
    strategy.dca_add(
        trade, FakeDF(rsi=10.0, j=-1.0), {"close": 90.0},
        _current_time(), 90.0,
    )
    # 模拟成交但 order_filled 未触发：持仓数量已变化
    trade.amount = 1.5
    blocked = strategy._reconcile_pending_action(trade, _current_time())
    assert blocked is True
    assert trade.get_custom_data("dca_count") == 1
    assert trade.get_custom_data("dca_done") is True
    assert trade.get_custom_data("dca_pending_action") is None


def test_tp_reduce_defers_state_until_fill_and_ignores_non_matching_order():
    cfg = {
        "amount_mode": "amount",
        "tp": {"enable": True, "rebuy_enable": False, "reduce_amount": 10.0},
        "loss_tp": {},
    }
    strategy = _make_strategy(cfg, roi=(0.05, 10))
    trade = FakeTrade(amount=1.0, open_rate=100.0, stake_amount=50.0)
    result = strategy.tp_reduce(
        trade, {"close": 110.0}, 0.10, 50.0, 110.0, _current_time(),
    )
    assert result == (-50.0, "tp_amount")
    assert trade.get_custom_data("last_tp_time") is None
    assert trade.get_custom_data("need_rebuy") is None
    assert trade.get_custom_data("dca_pending_action") is not None

    # 不匹配的订单 tag 不确认
    assert strategy._confirm_pending_from_order(
        trade, "tp_30",
        SimpleNamespace(status="closed", ft_order_tag="tp_30"),
    ) is False
    assert trade.get_custom_data("last_tp_time") is None

    # 匹配 tag 成交后确认
    assert strategy._confirm_pending_from_order(
        trade, "tp_amount",
        SimpleNamespace(status="closed", ft_order_tag="tp_amount"),
    ) is True
    assert trade.get_custom_data("last_tp_time") is not None
    assert trade.get_custom_data("need_rebuy") is False
    assert trade.get_custom_data("last_tp_margin") == 50.0
    assert trade.get_custom_data("dca_pending_action") is None
