"""弹性仓位实盘/回测配置统一测试。"""
import ast
import copy
import sys
import types
from pathlib import Path

import numpy as np

from app.core.defaults import GRID_DEFAULTS
from app.services.backtest_config import _build_config_for_backtest
from app.services.config_service import BASE_TEMPLATE, ConfigService

ROOT = Path(__file__).resolve().parent.parent


def _grid_bot(**grid_overrides):
    grid = copy.deepcopy(GRID_DEFAULTS)
    grid.update({
        "smart_range_mode": "moderate",
        "dynamic_whitelist": True,
        "elastic_slots": {"enable": True, "max_expand": 2, "zombie_idle_hours": 168.0},
    })
    grid.update(grid_overrides)
    return {
        "id": 85,
        "name": "grid-scanner",
        "pair": [{"name": "BTC/USDT:USDT"}],
        "capital": 1000,
        "stakeAmount": 10,
        "leverage": 5,
        "maxOpenTrades": 5,
        "dryRun": True,
        "enableLong": True,
        "enableShort": False,
        "exchangeAccountJson": {
            "exchange": "binance",
            "apiKey": "k",
            "apiSecret": "s",
        },
        "strategyType": "grid",
        "tradingMode": "futures",
        "marginMode": "cross",
        "hedgeMode": False,
        "gridConfig": {"grid": grid},
        "longConfig": {},
        "shortConfig": {},
    }


def test_backtest_payload_matches_live_payload():
    bot = _grid_bot()
    assert _build_config_for_backtest(bot) == ConfigService.build_payload_from_bot(bot)


def test_backtest_scanner_bot_keeps_elastic_slots_enabled():
    bot = _grid_bot()
    payload = _build_config_for_backtest(bot)
    assert payload["base"]["pairSelectionMode"] == "scanner"

    cfg = ConfigService._build_config(
        bot_id=0,
        side="long",
        base=payload["base"],
        strategy_params=payload["gridConfig"],
        strategy_type="grid",
        template=BASE_TEMPLATE,
        port=8000,
        db_file=":memory:",
    )
    elastic = cfg["custom_params"]["config"]["grid"]["elastic_slots"]
    assert elastic["enable"] is True
    assert elastic["base_max_open"] == 5
    assert cfg["max_open_trades"] == 7


def test_build_config_infers_scanner_when_payload_omits_mode():
    bot = _grid_bot()
    payload = ConfigService.build_payload_from_bot(bot)
    payload["base"].pop("pairSelectionMode")
    cfg = ConfigService._build_config(
        bot_id=0,
        side="long",
        base=payload["base"],
        strategy_params=payload["gridConfig"],
        strategy_type="grid",
        template=BASE_TEMPLATE,
        port=8000,
        db_file=":memory:",
    )
    assert cfg["custom_params"]["config"]["grid"]["elastic_slots"]["enable"] is True
    assert cfg["max_open_trades"] == 7


def test_manual_and_hedge_modes_force_elastic_off():
    for overrides in (
        {"smart_range_mode": "", "dynamic_whitelist": False},
        {"hedge_mode": True},
    ):
        bot = _grid_bot(**overrides)
        payload = _build_config_for_backtest(bot)
        assert payload["base"]["pairSelectionMode"] != "scanner"
        cfg = ConfigService._build_config(
            bot_id=0,
            side="long",
            base=payload["base"],
            strategy_params=payload["gridConfig"],
            strategy_type="grid",
            template=BASE_TEMPLATE,
            port=8000,
            db_file=":memory:",
        )
        assert cfg["custom_params"]["config"]["grid"]["elastic_slots"]["enable"] is False
        assert cfg["max_open_trades"] == 5


def _load_elastic_candidate_score():
    tree = ast.parse((ROOT / "strategies" / "GridBotBase.py").read_text(encoding="utf-8"))
    cls = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "GridBotBase"
    )
    fn = next(
        n for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_elastic_candidate_score"
    )
    namespace = {"np": np}
    exec(
        compile(ast.Module(body=[fn], type_ignores=[]), "GridBotBase.py", "exec"),
        namespace,
    )  # noqa: S102
    return namespace["_elastic_candidate_score"]


class _FakeSelf:
    def __init__(self, backtesting, historical_scores=None):
        self._backtesting = backtesting
        self._historical_universe_scores = historical_scores

    def _is_backtesting(self):
        return self._backtesting

    def _whitelist_state_key(self):
        return "grid_whitelist_state_85_long"


def _install_fake_config_manager(monkeypatch, store):
    class _CM:
        @classmethod
        def get_bot_kv(cls, key, default=None):
            return store.get(key, default)

    core_mod = types.ModuleType("core")
    cm_mod = types.ModuleType("core.config_manager")
    cm_mod.ConfigManager = _CM
    monkeypatch.setitem(sys.modules, "core", core_mod)
    monkeypatch.setitem(sys.modules, "core.config_manager", cm_mod)


def test_elastic_score_reads_live_scanner_scores(monkeypatch):
    fn = _load_elastic_candidate_score()
    _install_fake_config_manager(
        monkeypatch,
        {"grid_whitelist_state_85_long": {"whitelist": ["A"], "scores": {"A": 72.5}}},
    )
    self_obj = _FakeSelf(backtesting=False)
    assert fn(self_obj, "A") == 72.5
    assert fn(self_obj, "B") is None


def test_elastic_score_backtest_uses_historical_scores(monkeypatch):
    fn = _load_elastic_candidate_score()
    _install_fake_config_manager(
        monkeypatch,
        {"grid_whitelist_state_85_long": {"scores": {"A": 99.0}}},
    )
    self_obj = _FakeSelf(backtesting=True, historical_scores={"A": 61.0})
    assert fn(self_obj, "A") == 61.0
    assert fn(_FakeSelf(backtesting=True), "A") is None
